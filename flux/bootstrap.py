"""Cria o repositório privado do cluster no GitHub, instala o Flux e a chave dos segredos.

Roda dentro do Docker; veja o README.md. A pasta do cluster (/cluster) vira o
próprio repositório. Pode ser executado de novo sem risco: ele aproveita o que
já existe e nunca sobrescreve arquivos seus.
"""

import base64
import getpass
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from pykeepass import PyKeePass, create_database
from pykeepass.exceptions import CredentialsError

CLUSTER = Path("/cluster")
KUBECONFIG = CLUSTER / "generated" / "kubeconfig"
TEMPLATE = Path(__file__).parent / "template"
FLUX_PATH = "flux"
VAULT = CLUSTER / "secrets.kdbx"
OLD_VAULT = CLUSTER / "talos.kdbx"  # nome usado por versões antigas

# Segredos no Git: o SOPS cifra com a chave pública, e o Flux decifra com a privada
SOPS_CONFIG = CLUSTER / ".sops.yaml"
SOPS_SECRET = "sops-age"
AGE_KEY = "age.agekey"  # o Flux só reconhece chaves age com esta extensão
DECRYPTION = f"""\
  decryption:
    provider: sops
    secretRef:
      name: {SOPS_SECRET}
"""

# Únicos arquivos do cluster enviados ao GitHub, além dos que vêm do template
CLUSTER_FILES = ("cluster.env", SOPS_CONFIG.name)

VALID_REPO = re.compile(r"([A-Za-z0-9-]+/)?[A-Za-z0-9._-]+")


class BootstrapError(Exception):
    """Erro esperado, mostrado ao usuário sem stack trace."""


# --- Conversa com o usuário ---


def step(title):
    print(f"\n==> {title}")


def ask(question, env_hint, default):
    if not sys.stdin.isatty():
        raise BootstrapError(f"Falta uma resposta. Rode o docker com -it ou passe -e {env_hint}")
    return input(question).strip() or default


# --- Comandos ---


def run(*command, check=True, stdin=None):
    """Executa um comando e devolve a saída; levanta BootstrapError se falhar."""
    result = subprocess.run(command, capture_output=True, text=True, input=stdin)
    if check and result.returncode != 0:
        raise BootstrapError(f"{command[0]} falhou: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip() if result.returncode == 0 else ""


def git(*command, check=True):
    return run("git", "-C", str(CLUSTER), *command, check=check)


def configure_git(user):
    """Configura o Git só neste container, por variáveis de ambiente."""
    name = user["login"]
    email = f"{user['id']}+{name}@users.noreply.github.com"
    options = {
        "safe.directory": str(CLUSTER),  # a pasta pertence ao usuário, e o container roda como root
        "credential.https://github.com.helper": "!gh auth git-credential",
        "user.name": name,
        "user.email": email,
    }
    os.environ["GIT_CONFIG_COUNT"] = str(len(options))
    for index, (key, value) in enumerate(options.items()):
        os.environ[f"GIT_CONFIG_KEY_{index}"] = key
        os.environ[f"GIT_CONFIG_VALUE_{index}"] = value


def fix_owner():
    """O container roda como root: devolve os arquivos ao dono da pasta montada."""
    owner = CLUSTER.stat()
    for path in CLUSTER.rglob("*"):
        try:
            os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)
        except OSError:
            pass  # alguns sistemas de arquivos do Windows não têm dono


# --- Cofre KeePass ---


def ask_password(question):
    if password := os.environ.get("KDBX_PASSWORD"):
        return password
    if not sys.stdin.isatty():
        raise BootstrapError("Falta a senha do cofre. Rode o docker com -it ou passe -e KDBX_PASSWORD")
    return getpass.getpass(question)


def rename_old_vault():
    if not OLD_VAULT.exists():
        return
    if VAULT.exists():
        raise BootstrapError(f"Há dois cofres na pasta: {OLD_VAULT.name} e {VAULT.name}. Deixe só o atual, como {VAULT.name}.")
    OLD_VAULT.rename(VAULT)
    print(f"O cofre {OLD_VAULT.name} agora se chama {VAULT.name}.")


def open_vault():
    if not VAULT.exists():
        raise BootstrapError(f"Falta o cofre {VAULT.name} na pasta do cluster.")
    for _ in range(3):
        try:
            return PyKeePass(VAULT, password=ask_password(f"Senha do cofre {VAULT.name}: "))
        except CredentialsError:
            if os.environ.get("KDBX_PASSWORD"):
                break
            print("Senha incorreta.")
    raise BootstrapError("Senha do cofre incorreta.")


def new_vault():
    """Para clusters que não foram criados pelo instalador do Talos. Só vai para o disco em save_vault."""
    print(f"\n  A chave dos segredos fica cifrada em {VAULT.name}. Anote a senha: não há como recuperá-la.\n")
    while True:
        password = ask_password("Crie uma senha (mínimo de 12 caracteres): ")
        if len(password) < 12:
            problem = "A senha precisa ter pelo menos 12 caracteres."
        elif password != ask_password("Repita a senha: "):
            problem = "As senhas são diferentes."
        else:
            return create_database("/dev/shm/novo.kdbx", password=password)
        if os.environ.get("KDBX_PASSWORD"):
            raise BootstrapError(problem)
        print(problem)


def vault_contents(vault):
    # O KeePass grava campo vazio como nulo; para a conferência, são iguais
    entries = [(entry.path, entry.username or "", entry.password or "") for entry in vault.entries]
    return entries, [(file.filename, file.data) for file in vault.attachments]


def save_vault(vault):
    """Só troca o cofre depois de reabrir a cópia nova e conferir tudo o que há nela."""
    expected = vault_contents(vault)
    draft = VAULT.with_suffix(".tmp.kdbx")
    vault.save(draft)
    draft.chmod(0o600)
    if vault_contents(PyKeePass(draft, password=vault.password)) != expected:
        draft.unlink()
        raise BootstrapError("Não consegui gravar o cofre corretamente. O original não foi alterado.")
    draft.replace(VAULT)


# --- Chave dos segredos (age + SOPS) ---


def vault_key(vault):
    attachment = vault.find_attachments(filename=AGE_KEY, first=True)
    return attachment.data.decode() if attachment else ""


def cluster_key():
    found = run("kubectl", "-n", "flux-system", "get", "secret", SOPS_SECRET, "--ignore-not-found", "-o", "json")
    if not found:
        return ""
    data = json.loads(found).get("data") or {}
    if AGE_KEY not in data:
        raise BootstrapError(f"O Secret {SOPS_SECRET} do cluster não contém {AGE_KEY}.")
    return base64.b64decode(data[AGE_KEY]).decode()


def install_cluster_key(key):
    if not run("kubectl", "get", "namespace", "flux-system", "--ignore-not-found", "-o", "name"):
        run("kubectl", "create", "namespace", "flux-system")
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": SOPS_SECRET, "namespace": "flux-system"},
        "stringData": {AGE_KEY: key},
    }
    # Pela entrada padrão, para a chave não passar pelo disco nem pela lista de processos
    run("kubectl", "create", "-f", "-", stdin=json.dumps(secret))


def public_key(key):
    return run("age-keygen", "-y", stdin=key)


def prepare_age_key(vault):
    """Deixa a mesma chave no cofre, no cluster e no .sops.yaml. Devolve se o cofre mudou."""
    step("Chave dos segredos")
    in_vault, in_cluster = vault_key(vault), cluster_key()
    key = in_vault or in_cluster
    if not key:
        if SOPS_CONFIG.exists():
            raise BootstrapError(
                f"O repositório já tem um {SOPS_CONFIG.name}, mas a chave dele não está no cofre nem no cluster.\n"
                f"Restaure a cópia mais recente do {VAULT.name}: uma chave nova não abriria os segredos atuais."
            )
        key = run("age-keygen", "-pq") + "\n"  # híbrida: ML-KEM-768 (pós-quântica) + X25519
    public = public_key(key)
    if in_vault and in_cluster and public_key(in_cluster) != public:
        raise BootstrapError("A chave do cofre é diferente da que está no cluster. Nada foi alterado.")
    if SOPS_CONFIG.exists() and public not in SOPS_CONFIG.read_text():
        raise BootstrapError(f"O {SOPS_CONFIG.name} usa uma chave diferente da que está no cofre ou no cluster.")

    if not in_vault:  # primeiro o cofre: a chave nunca existe só no cluster
        entry = vault.add_entry(vault.root_group, f"SOPS - {cluster_name()}", "", "")
        entry.add_attachment(vault.add_binary(key.encode()), AGE_KEY)
        save_vault(vault)
        print(f"Chave guardada em {VAULT.name}.")
    if not in_cluster:
        install_cluster_key(key)
        print("Chave instalada no cluster.")
    if not SOPS_CONFIG.exists():
        SOPS_CONFIG.write_text(
            "# Só tem a chave pública: pode ir para o Git\n"
            "creation_rules:\n"
            "  - path_regex: \\.sops\\.ya?ml$\n"
            "    encrypted_regex: ^(data|stringData)$\n"
            f"    age: {public}\n"
        )
    if in_vault and in_cluster:
        print("Já configurada.")
    return not in_vault


def enable_decryption():
    """Repositórios criados por versões antigas não têm o trecho que manda o Flux decifrar."""
    for name in ("infrastructure", "apps"):
        path = CLUSTER / FLUX_PATH / f"{name}.yaml"
        text = path.read_text()
        if re.search(r"^  decryption:", text, re.M):
            continue
        if len(re.findall(r"^spec:\n", text, re.M)) != 1:
            raise BootstrapError(f"Inclua este trecho no spec de {FLUX_PATH}/{name}.yaml e rode de novo:\n{DECRYPTION}")
        path.write_text(re.sub(r"^spec:\n", lambda match: match[0] + DECRYPTION, text, flags=re.M))
        print(f"Decifragem ativada em {FLUX_PATH}/{name}.yaml.")


# --- GitHub ---


def login():
    """Entra no GitHub. O acesso fica só na memória do container."""
    if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        if not sys.stdin.isatty():
            raise BootstrapError("Falta o acesso ao GitHub. Rode o docker com -it ou passe -e GH_TOKEN")
        step("Entre no GitHub")
        print("""
  1. Copie o código que aparece abaixo e aperte Enter.
  2. Abra https://github.com/login/device no navegador e cole o código.
""")
        # "ssh" com "--skip-ssh-key" só evita perguntas extras; o Git daqui usa https
        command = [
            "gh", "auth", "login", "--hostname", "github.com", "--web", "--expiring", "--clipboard=false",
            "--git-protocol", "ssh", "--skip-ssh-key",
        ]  # fmt: skip
        # O container não tem navegador; "true" evita uma mensagem de erro
        if subprocess.run(command, env={**os.environ, "GH_BROWSER": "true"}).returncode != 0:
            raise BootstrapError("Não consegui entrar no GitHub.")
    return json.loads(run("gh", "api", "user"))


def current_repo():
    """O repositório ao qual a pasta já está ligada, como dono/nome."""
    if not (CLUSTER / ".git").exists():
        return ""
    match = re.search(r"github\.com[:/](.+?)(\.git)?$", git("config", "remote.origin.url", check=False))
    return match[1] if match else ""


def cluster_name():
    settings = CLUSTER / "cluster.env"
    match = re.search(r"^CLUSTER_NAME=(\S+)", settings.read_text(), re.M) if settings.exists() else None
    return match[1] if match else "home"


def choose_repo(user):
    """Devolve (dono/nome, dados do GitHub), criando o repositório se preciso."""
    linked = current_repo()
    default = f"{cluster_name()}-cluster"
    name = os.environ.get("REPO") or linked
    if not name:
        step("Repositório do cluster")
        name = ask(f"Nome [Enter para usar {default}]: ", f"REPO={default}", default)
    if not VALID_REPO.fullmatch(name):
        raise BootstrapError(f"Nome de repositório inválido: {name}")
    if "/" not in name:
        name = f"{user['login']}/{name}"
    if linked and linked.lower() != name.lower():
        raise BootstrapError(f"Esta pasta já está ligada ao repositório {linked}.")

    step(f"Preparando o repositório {name}")
    found = run("gh", "api", f"repos/{name}", check=False)
    if not found:
        run("gh", "repo", "create", name, "--private", "--description", "Meu cluster, gerenciado pelo Flux")
        print("Criado, privado.")
        found = run("gh", "api", f"repos/{name}")
    elif not linked and not os.environ.get("REPO"):
        answer = ask("Ele já existe. Usar mesmo assim? [s/N]: ", f"REPO={name}", "n")
        if answer.lower() not in ("s", "sim"):
            raise BootstrapError("Cancelado. Nada foi alterado.")
    repo = json.loads(found)
    if not repo["private"]:
        raise BootstrapError(f"{name} é público. O repositório do cluster precisa ser privado.")
    return name, repo


# --- Arquivos ---


def link_folder(repo):
    """Liga a pasta do cluster ao repositório, sem sobrescrever arquivos locais."""
    branch = repo["default_branch"]
    if not (CLUSTER / ".git").exists():
        run("git", "init", "--quiet", "-b", branch, str(CLUSTER))
        git("remote", "add", "origin", repo["clone_url"])
    git("fetch", "--quiet", "origin")
    if git("rev-parse", "--verify", "--quiet", f"origin/{branch}", check=False):
        if git("rev-parse", "--verify", "--quiet", "HEAD", check=False):
            git("pull", "--quiet", "--rebase", "--autostash", "origin", branch)
        else:
            git("reset", "--quiet", "--mixed", f"origin/{branch}")
            missing = git("ls-files", "--deleted", "-z").split("\0")
            for path in filter(None, missing):
                git("checkout", "--", path)
            git("branch", "--quiet", f"--set-upstream-to=origin/{branch}")
    return branch


def push_files(branch):
    """Copia o que falta do template e envia ao GitHub."""
    paths = [name for name in CLUSTER_FILES if (CLUSTER / name).exists()]
    for source in sorted(path for path in TEMPLATE.rglob("*") if path.is_file()):
        relative = source.relative_to(TEMPLATE)
        # "gitignore" sem ponto, para não valer dentro do repositório da ferramenta
        target = CLUSTER / (".gitignore" if str(relative) == "gitignore" else relative)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        paths.append(str(target.relative_to(CLUSTER)))
    enable_decryption()

    git("add", "--", *paths)
    if git("diff", "--cached", "--name-only"):
        git("commit", "--quiet", "-m", "Configura o cluster")
    git("push", "--quiet", "--set-upstream", "origin", branch)
    print("Arquivos enviados.")


# --- Flux ---


def check_cluster():
    step("Procurando o cluster")
    if not KUBECONFIG.exists():
        raise BootstrapError("Falta generated/kubeconfig na pasta do cluster. Instale a máquina primeiro (talos/README.md).")
    try:
        print(run("kubectl", "get", "nodes", "--request-timeout=15s"))
    except BootstrapError as error:
        raise BootstrapError(f"Não consegui falar com o cluster. A máquina está ligada?\n{error}") from None


def install_flux(user, name, branch):
    step("Instalando o Flux (alguns minutos)")
    owner, repository = name.split("/")
    command = [
        "flux", "bootstrap", "github",
        f"--owner={owner}", f"--repository={repository}",
        f"--branch={branch}", f"--path={FLUX_PATH}",
        "--private=true", f"--personal={str(owner.lower() == user['login'].lower()).lower()}",
    ]  # fmt: skip
    # O token só cadastra a chave de leitura que o cluster vai usar; ele não vai para o cluster
    environment = {**os.environ, "GITHUB_TOKEN": run("gh", "auth", "token")}
    if subprocess.run(command, env=environment).returncode != 0:
        raise BootstrapError("A instalação do Flux falhou. Rode o mesmo comando de novo para continuar.")
    git("pull", "--quiet", "--rebase", "--autostash", "origin", branch)

    step("Conferindo se o Flux aplica o repositório")
    for kustomization in ("infrastructure", "apps"):
        run(
            "kubectl", "-n", "flux-system", "wait", "--for=condition=Ready",
            f"kustomization/{kustomization}", "--timeout=5m",
        )  # fmt: skip
    print(run("flux", "get", "kustomizations"))


def main():
    if not CLUSTER.is_dir():
        raise BootstrapError('Falta a pasta do cluster. Rode o docker com -v "${PWD}/clusters/home:/cluster"')
    check_cluster()
    try:
        step("Cofre do cluster")
        rename_old_vault()
        vault = open_vault() if VAULT.exists() else new_vault()
        user = login()
        configure_git(user)
        name, repo = choose_repo(user)
        branch = link_folder(repo)
        vault_changed = prepare_age_key(vault)
        push_files(branch)
        install_flux(user, name, branch)
    finally:
        fix_owner()

    step("Pronto! O Flux está cuidando do seu cluster.")
    print(f"""
  Repositório: https://github.com/{name}
  A pasta do cluster agora é uma cópia dele: altere os arquivos, faça commit e
  push, e o Flux aplica sozinho.

  O cofre {VAULT.name} NÃO foi enviado. Guarde uma cópia dele fora deste computador.""")
    if vault_changed:
        print("  Ele acabou de receber a chave dos segredos: cópias antigas não a têm, então copie de novo.")


if __name__ == "__main__":
    # "docker stop" vira uma interrupção normal, para o fix_owner sempre rodar
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        # "docker run ... flux get all", "... kubectl ..." e "... sops ..." também funcionam
        if sys.argv[1:2] in (["flux"], ["kubectl"], ["sops"]):
            if sys.argv[1:3] in (["sops", "decrypt"], ["sops", "edit"]):  # cifrar só usa a chave pública
                os.environ["SOPS_AGE_KEY"] = vault_key(open_vault())
            os.execvp(sys.argv[1], sys.argv[1:])
        if sys.argv[1:]:
            raise BootstrapError(f"Comando desconhecido: {sys.argv[1]}. Rode sem argumentos para instalar.")
        main()
    except BootstrapError as error:
        sys.exit(f"\nERRO: {error}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nInterrompido. Rode o mesmo comando para continuar.")
