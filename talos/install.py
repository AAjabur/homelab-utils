"""Instala o Talos em uma máquina e entrega um Kubernetes acessível.

Roda dentro do Docker; veja o README.md. Pode ser executado de novo sem risco:
se a máquina já estiver instalada, ele só continua de onde parou.
"""

import errno
import getpass
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from jinja2 import StrictUndefined, Template
from pykeepass import PyKeePass, create_database
from pykeepass.exceptions import CredentialsError

CLUSTER = Path("/cluster")
GENERATED = CLUSTER / "generated"
SETTINGS = CLUSTER / "cluster.env"
VAULT = CLUSTER / "secrets.kdbx"
OLD_VAULT = CLUSTER / "talos.kdbx"  # nome usado por versões antigas
PLAIN_SECRETS = CLUSTER / "talos.secret.yaml"  # versões antigas do instalador
TALOSCONFIG = GENERATED / "talosconfig"
KUBECONFIG = GENERATED / "kubeconfig"
TOPF_FOLDER = Path("/talos")  # pasta talos/ do repositório do cluster

# Chaves abertas ficam só na memória do container e somem quando ele termina
MEMORY = Path(tempfile.mkdtemp(dir="/dev/shm"))
SECRETS = MEMORY / "talos.secret.yaml"
MACHINE_PATCH = Path(__file__).parent / "templates" / "machine-patch.yaml.j2"

DEFAULTS = {"CLUSTER_NAME": "home", "NODE_HOSTNAME": "cp-01", "NODE_IP": "", "DISK": ""}

VIRTUAL_DISK = re.compile(r"/dev/(loop|zram|ram|dm-|md|sr|nbd|drbd)")
VALID_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
SAFE_DISK_ID = re.compile(r'[^"\\\x00-\x1f\x7f]+')

PHASES = {
    "offline": "aguardando a máquina responder...",
    "pending": "procurando o disco...",
    "installing": "gravando no disco...",
    "waiting-for-reboot": "gravado; reiniciando...",
    "installed": "instalado.",
}


class InstallError(Exception):
    """Erro esperado, mostrado ao usuário sem stack trace."""


# --- Conversa com o usuário ---


def step(title):
    print(f"\n==> {title}")


def ask(question, env_hint, default=""):
    if not sys.stdin.isatty():
        raise InstallError(f"Falta uma resposta. Rode o docker com -it ou passe -e {env_hint}")
    return input(question).strip() or default


# --- Configurações ---


def load_settings():
    """Junta os padrões, o cluster.env e o que veio por -e, nesta ordem de prioridade."""
    settings = dict(DEFAULTS)
    if SETTINGS.exists():
        for line in SETTINGS.read_text().splitlines():
            key, _, value = line.partition("=")
            if key in settings and value:
                settings[key] = value
    settings.update({key: os.environ[key] for key in settings if os.environ.get(key)})

    for key in ("CLUSTER_NAME", "NODE_HOSTNAME"):
        if not VALID_NAME.fullmatch(settings[key]):
            raise InstallError(f"{key} inválido: use letras minúsculas, números e hífen.")

    if settings["NODE_IP"]:
        check_ip(settings["NODE_IP"])
    return settings


def check_ip(ip):
    try:
        return ipaddress.IPv4Address(ip)
    except ValueError:
        raise InstallError(f"IP inválido: {ip}") from None


def fix_owner():
    """O container roda como root: devolve os arquivos ao dono da pasta montada."""
    owner = CLUSTER.stat()
    for path in (SETTINGS, VAULT, GENERATED, *GENERATED.glob("*")):
        if path.exists():
            try:
                os.chown(path, owner.st_uid, owner.st_gid)
            except OSError:
                pass  # alguns sistemas de arquivos do Windows não têm dono


# --- Cofre KeePass ---


def has_secrets():
    return VAULT.exists() or PLAIN_SECRETS.exists()


def ask_password(question):
    if password := os.environ.get("KDBX_PASSWORD"):
        return password
    if not sys.stdin.isatty():
        raise InstallError("Falta a senha do cofre. Rode o docker com -it ou passe -e KDBX_PASSWORD")
    return getpass.getpass(question)


def rename_old_vault():
    if not OLD_VAULT.exists():
        return
    if VAULT.exists():
        raise InstallError(f"Há dois cofres na pasta: {OLD_VAULT.name} e {VAULT.name}. Deixe só o atual, como {VAULT.name}.")
    OLD_VAULT.rename(VAULT)
    print(f"O cofre {OLD_VAULT.name} agora se chama {VAULT.name}.")


def open_vault():
    """Copia as chaves do cofre para a memória."""
    for _ in range(3):
        try:
            vault = PyKeePass(VAULT, password=ask_password(f"Senha do cofre {VAULT.name}: "))
        except CredentialsError:
            if os.environ.get("KDBX_PASSWORD"):
                break
            print("Senha incorreta.")
            continue
        attachment = vault.find_attachments(filename=SECRETS.name, first=True)
        if not attachment:
            raise InstallError(f"O cofre {VAULT.name} não contém {SECRETS.name}.")
        SECRETS.write_bytes(attachment.data)
        return
    raise InstallError("Senha do cofre incorreta.")


def create_vault(cluster_name):
    """Guarda em um cofre novo as chaves que estão na memória."""
    step("Senha do cofre")
    print(f"""
  As chaves do cluster ficam cifradas em {VAULT.name}, que abre no KeePassXC.
  Anote a senha em um lugar seguro: sem ela não há como recuperar as chaves.
""")
    while True:
        password = ask_password("Crie uma senha (mínimo de 12 caracteres): ")
        if len(password) < 12:
            problem = "A senha precisa ter pelo menos 12 caracteres."
        elif password != ask_password("Repita a senha: "):
            problem = "As senhas são diferentes."
        else:
            break
        if os.environ.get("KDBX_PASSWORD"):
            raise InstallError(problem)
        print(problem)

    # Só vira o cofre definitivo depois de reaberto e conferido
    draft = VAULT.with_suffix(".tmp")
    vault = create_database(draft, password=password)
    entry = vault.add_entry(vault.root_group, f"Talos - {cluster_name}", "", "")
    entry.add_attachment(vault.add_binary(SECRETS.read_bytes()), SECRETS.name)
    vault.save()
    saved = PyKeePass(draft, password=password).find_attachments(filename=SECRETS.name, first=True)
    if not saved or saved.data != SECRETS.read_bytes():
        draft.unlink()
        raise InstallError("Não consegui gravar o cofre corretamente.")
    draft.replace(VAULT)
    print(f"Chaves guardadas em {VAULT.name}.")


def load_secrets(cluster_name):
    """Deixa as chaves prontas na memória: do cofre, de um arquivo antigo ou novas."""
    if SECRETS.exists():
        return
    if VAULT.exists():
        open_vault()
        return
    if PLAIN_SECRETS.exists():
        SECRETS.write_bytes(PLAIN_SECRETS.read_bytes())
    else:
        run("talosctl", "gen", "secrets", "-o", str(SECRETS))
    create_vault(cluster_name)


def warn_plain_files():
    leftovers = [path for path in (PLAIN_SECRETS, GENERATED / "controlplane.yaml") if path.exists()]
    if leftovers:
        print("\n  ATENÇÃO: estes arquivos ainda têm as chaves abertas. Confira se o cofre")
        print("  abre no KeePassXC e depois apague-os:")
        for path in leftovers:
            print(f"    {path.relative_to(CLUSTER)}")


# --- talosctl ---


def run(*command, timeout=60):
    """Executa um comando e devolve a saída; levanta InstallError se falhar."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise InstallError(f"{command[0]} não respondeu a tempo.") from None
    if result.returncode != 0:
        raise InstallError(result.stderr.strip() or result.stdout.strip())
    return result.stdout


def parse_specs(output):
    """O talosctl imprime vários objetos JSON em sequência, sem separador."""
    decoder, specs, text = json.JSONDecoder(), [], output.strip()
    while text:
        resource, end = decoder.raw_decode(text)
        specs.append(resource["spec"])
        text = text[end:].lstrip()
    return specs


def talos_version(*args):
    """Versão do talosctl ou, com --insecure, a da máquina ligada pelo pendrive."""
    tags = re.findall(r"Tag:\s*(v\S+)", run("talosctl", "version", *args, timeout=15))
    return tags[-1] if tags else ""


class Node:
    def __init__(self, ip):
        self.ip = ip
        self.auth = ("--talosconfig", str(TALOSCONFIG), "-e", ip, "-n", ip)

    def get_insecure(self, *resource):
        """Consulta a máquina ligada pelo pendrive, ainda sem configuração."""
        output = run("talosctl", "get", *resource, "--insecure", "-n", self.ip, "-o", "json", timeout=15)
        return parse_specs(output)

    def secure(self, *command, timeout=30):
        """Fala com a máquina já configurada por este cluster."""
        return run("talosctl", *self.auth, *command, timeout=timeout)

    def is_waiting_for_install(self):
        try:
            self.get_insecure("disks")
        except InstallError:
            return False
        return True

    def install_status(self):
        """Devolve (fase, erro) da instalação."""
        try:
            output = self.secure(
                "get", "unattendedinstallstatuses", "unattended-install", "-o", "json", timeout=15
            )
        except InstallError:
            return "offline", ""
        spec = parse_specs(output)[0]
        return spec.get("phase", "pending"), spec.get("error", "")

    def network(self):
        """Placa, rede, roteador e DNS que a máquina recebeu do DHCP."""
        for address in self.get_insecure("addresses"):
            if address["address"].split("/")[0] == self.ip:
                link, interface = address["linkName"], ipaddress.IPv4Interface(address["address"])
                break
        else:
            raise InstallError(f"Não encontrei a placa de rede com o IP {self.ip}.")
        gateways = [
            route["gateway"]
            for route in self.get_insecure("routes")
            if route.get("outLinkName") == link
            and route.get("dst") in ("", None, "0.0.0.0/0")
            and "." in (route.get("gateway") or "")
        ]
        if not gateways:
            raise InstallError("A máquina não recebeu o endereço do roteador. Confira o cabo de rede.")
        dns = [server for spec in self.get_insecure("resolvers") for server in spec.get("dnsServers") or []]
        return {
            "link": link,
            "subnet": interface.network,
            "gateway": gateways[0],
            "nameservers": list(dict.fromkeys(dns)) or [gateways[0]],
        }


def generate_config(settings, kind, output, *extra):
    run(
        "talosctl", "gen", "config", settings["CLUSTER_NAME"], f"https://{settings['NODE_IP']}:6443",
        "--with-secrets", str(SECRETS),
        "--with-docs=false", "--with-examples=false",
        "--output-types", kind, "--output", str(output), "--force",
        *extra,
    )  # fmt: skip


# --- IP fixo ---


def probe(ip):
    """Tenta falar com um IP. Devolve (resposta do TCP, respondeu ao ping)."""
    with socket.socket() as connection:
        connection.settimeout(6)  # o Linux leva cerca de 3s para desistir do ARP
        tcp = connection.connect_ex((ip, 50000))  # EAGAIN se ninguém responder a tempo
    ping = subprocess.run(["ping", "-c", "1", "-W", "2", ip], capture_output=True).returncode == 0
    return tcp, ping


def probe_all(ips):
    """Checa vários IPs em paralelo, com um pequeno intervalo entre eles.

    O Linux limita quantos erros EHOSTUNREACH emite de uma vez; sem o intervalo,
    alguns se perdem e um IP livre parece ocupado.
    """
    with ThreadPoolExecutor(max(len(ips), 1)) as pool:
        pending = []
        for ip in ips:
            pending.append(pool.submit(probe, ip))
            time.sleep(0.2)
        return {ip: future.result() for ip, future in zip(ips, pending)}


def ips_in_use(ips):
    """Devolve (IPs ocupados, se a checagem é confiável).

    Só o ping não basta: muitos aparelhos o ignoram. Mas todos respondem ao ARP, e
    quando ninguém responde o Linux devolve EHOSTUNREACH: o IP está mesmo livre.
    No Docker Desktop (Windows e Mac) esse erro não chega ao container, e então
    só resta o ping.
    """
    results = probe_all(ips)
    for _ in range(2):  # silêncio só vale depois de repetir
        results |= probe_all([ip for ip, (tcp, ping) in results.items() if tcp == errno.EAGAIN and not ping])
    reliable = any(tcp == errno.EHOSTUNREACH for tcp, _ in results.values())
    used = {ip for ip, (tcp, ping) in results.items() if ping or (reliable and tcp != errno.EHOSTUNREACH)}
    return used, reliable


def candidate_ips(subnet, excluded):
    """Finais altos (.250, .249...), que os roteadores raramente distribuem."""
    last = int(subnet.broadcast_address) - 5
    ips = (ipaddress.IPv4Address(number) for number in range(last, last - 5, -1))
    return [str(ip) for ip in ips if ip in subnet and ip != subnet.network_address and str(ip) not in excluded]


def choose_ip(boot_ip, network, configured):
    step("IP fixo da máquina")
    subnet, gateway = network["subnet"], network["gateway"]
    candidates = candidate_ips(subnet, {gateway, boot_ip})
    ip = configured
    while True:
        print("Procurando conflitos na rede...")
        to_check = [*candidates, ip] if ip and ip not in candidates else candidates
        used, reliable = ips_in_use(to_check) if to_check else (set(), False)
        if ip:
            address = check_ip(ip)
            if address not in subnet or address in (subnet.network_address, subnet.broadcast_address):
                print(f"{ip} não pertence à sua rede ({subnet}).")
            elif ip == gateway:
                print(f"{ip} é o endereço do roteador.")
            elif ip in used and ip != boot_ip:
                print(f"{ip} já está sendo usado por outro aparelho.")
            else:
                break

        free = [candidate for candidate in candidates if candidate not in used]
        suggestion = free[0] if free else ""
        print("""
  A máquina precisa de um endereço que nunca mude. Se o seu roteador distribui
  uma faixa de IPs (por exemplo, de .100 a .200), escolha um fora dela.
""")
        prompt = f"IP fixo [Enter para usar {suggestion}]: " if suggestion else "IP fixo: "
        while not (ip := ask(prompt, f"NODE_IP={suggestion or 'IP'}", suggestion)) or not is_ip(ip):
            print("Digite um IP, como 192.168.1.250.")

    if reliable:
        print(f"{ip} está livre.")
    else:
        print(f"{ip} não respondeu ao ping. Alguns aparelhos ignoram o ping, então confira no roteador se puder.")
    return ip


def is_ip(text):
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


# --- Discos ---


def installable_disks(node):
    """Discos em que faz sentido instalar. Pendrives ficam de fora."""
    return [
        disk
        for disk in node.get_insecure("disks")
        if disk.get("size")
        and not disk.get("readonly")
        and not disk.get("cdrom")
        and disk.get("transport") != "usb"
        and not VIRTUAL_DISK.match(disk["dev_path"])
    ]


def disk_id(disk, disks):
    """Identificador que não muda entre reinicializações, como serial:S4ABC123."""
    for field in ("serial", "wwid"):
        value = disk.get(field, "")
        unique = sum(other.get(field) == value for other in disks) == 1
        if unique and SAFE_DISK_ID.fullmatch(value):
            return f"{field}:{value}"
    return f"dev_path:{disk['dev_path']}"


def describe(disk):
    model = disk.get("model", "Disco sem nome")
    serial = disk.get("serial", "desconhecida")
    return f"{model} - {disk['pretty_size']} ({disk['dev_path']}, série {serial})"


def choose_disk(node, configured):
    """Devolve (identificador, disco), perguntando só se ainda não foi definido."""
    disks = installable_disks(node)
    if not disks:
        raise InstallError(f"Nenhum disco interno encontrado na máquina {node.ip}.")
    by_id = {disk_id(disk, disks): disk for disk in disks}

    if configured in by_id:
        return configured, by_id[configured]
    if configured:
        print(f"O disco configurado ({configured}) não está nesta máquina.")

    ids = list(by_id)
    print("Em qual disco instalar?\n")
    for number, disk in enumerate(by_id.values(), start=1):
        print(f"  [{number}] {describe(disk)}")
    print()
    while True:
        answer = ask("Digite o número do disco: ", f"DISK={ids[0]}")
        if answer in map(str, range(1, len(ids) + 1)):
            chosen = ids[int(answer) - 1]
            return chosen, by_id[chosen]
        print(f"Digite um número de 1 a {len(ids)}.")


# --- Etapas ---


def check_version(node):
    """O pendrive e o instalador precisam ser da mesma versão (v1.15.x com v1.15.x)."""
    installer = talos_version("--client")
    try:
        usb = talos_version("--insecure", "-n", node.ip)
    except InstallError as error:
        raise InstallError(f"Não consegui ler a versão do Talos no pendrive: {error}") from None
    if usb.split(".")[:2] != installer.split(".")[:2]:
        raise InstallError(
            f"O pendrive tem o Talos {usb}, mas o instalador é da versão {installer}.\n"
            "Grave o pendrive de novo (passo 1 do README) e rode o docker build outra vez (passo 3)."
        )

def confirm_wipe(settings, disk):
    step("Última conferência")
    print(f"""
  Máquina: {settings["NODE_HOSTNAME"]}
  IP fixo: {settings["NODE_IP"]}
  Disco:   {describe(disk)}

  TUDO O QUE ESTÁ NESTE DISCO SERÁ APAGADO, SEM VOLTA.

  Retire o pendrive agora: o Talos já está na memória e não precisa mais dele.
""")
    answer = os.environ.get("CONFIRM_WIPE") or ask("Digite APAGAR para instalar: ", "CONFIRM_WIPE=APAGAR")
    if answer != "APAGAR":
        raise InstallError("Cancelado. Nada foi apagado.")


def write_config(settings, network):
    """Gera os segredos (só na primeira vez) e a configuração da máquina."""
    load_secrets(settings["CLUSTER_NAME"])
    lines = ["# Gerado pelo instalador do Talos. Não contém segredos: pode ir para o Git."]
    lines += [f"{key}={value}" for key, value in settings.items()]
    lines += [f"# Instalado com o Talos {talos_version('--client')}"]
    SETTINGS.write_text("\n".join(lines) + "\n")
    SETTINGS.chmod(0o644)

    field, _, value = settings["DISK"].partition(":")
    patch = MEMORY / "machine-patch.yaml"
    template = Template(MACHINE_PATCH.read_text(), undefined=StrictUndefined)
    patch.write_text(
        template.render(
            hostname=settings["NODE_HOSTNAME"],
            disk_field=field,
            disk_value=value,
            link=network["link"],
            address=f"{settings['NODE_IP']}/{network['subnet'].prefixlen}",
            gateway=network["gateway"],
            nameservers=network["nameservers"],
        )
    )
    machine_config = MEMORY / "controlplane.yaml"
    generate_config(settings, "talosconfig", TALOSCONFIG)
    generate_config(settings, "controlplane", machine_config, "--config-patch-control-plane", f"@{patch}")
    run("talosctl", "validate", "-c", str(machine_config), "-m", "metal", "--strict")
    return machine_config


def install(boot, settings):
    """Instala a partir do pendrive. Depois disso, a máquina passa a usar o IP fixo."""
    check_version(boot)
    network = boot.network()
    step(f"Discos da máquina {boot.ip}")
    settings["DISK"], disk = choose_disk(boot, settings["DISK"])
    print(f"Disco: {describe(disk)}")
    settings["NODE_IP"] = choose_ip(boot.ip, network, settings["NODE_IP"])
    confirm_wipe(settings, disk)
    machine_config = write_config(settings, network)

    step("Enviando a configuração")
    try:
        run("talosctl", "apply-config", "--insecure", "-n", boot.ip, "-f", str(machine_config))
    except InstallError:
        # A troca de IP pode cortar a resposta. Só é erro se ela continuar esperando a configuração.
        if boot.is_waiting_for_install():
            raise


def wait_installed(node):
    step("Instalando o Talos (alguns minutos; a máquina reinicia sozinha)")
    deadline, last = time.monotonic() + 20 * 60, None
    while time.monotonic() < deadline:
        phase, error = node.install_status()
        if phase == "failed":
            raise InstallError(f"A instalação falhou: {error or 'sem detalhes'}")
        if phase != last:
            print(f"  {PHASES.get(phase, phase)}")
            last = phase
        if phase == "installed":
            return
        time.sleep(5)
    raise InstallError(
        "A máquina não ficou pronta em 20 minutos. Olhe a tela dela, confirme que o pendrive\n"
        f"foi retirado e que o IP continua {node.ip}, e rode o mesmo comando de novo."
    )


def start_kubernetes(node):
    step("Iniciando o Kubernetes (alguns minutos)")
    deadline = time.monotonic() + 10 * 60
    while True:
        try:
            node.secure("bootstrap")
            break
        except InstallError as error:
            if "AlreadyExists" in str(error):  # já iniciado em uma execução anterior
                break
            if time.monotonic() > deadline:
                raise InstallError(f"Não foi possível iniciar o Kubernetes: {error}") from None
            time.sleep(5)

    # Sem capturar a saída, para o usuário acompanhar o progresso
    health = subprocess.run(["talosctl", *node.auth, "health", "--wait-timeout", "15m"])
    if health.returncode != 0:
        raise InstallError("O Kubernetes não ficou pronto a tempo. Rode o mesmo comando de novo para continuar.")
    node.secure("kubeconfig", str(KUBECONFIG), "--merge=false", "--force")
    run("kubectl", "wait", "--for=condition=Ready", "nodes", "--all", "--timeout=5m", timeout=330)


def find_installed(settings):
    """A máquina no IP fixo, se este cluster já a configurou."""
    if not (has_secrets() and settings["NODE_IP"]):
        return None
    node = Node(settings["NODE_IP"])
    load_secrets(settings["CLUSTER_NAME"])
    step(f"Procurando a máquina {node.ip}")
    generate_config(settings, "talosconfig", TALOSCONFIG)
    if node.install_status()[0] != "offline":
        return node
    print("Ela não respondeu. Se estiver reiniciando, aperte Ctrl+C, espere um minuto e tente de novo.")
    return None


def find_booted():
    """A máquina ligada pelo pendrive, no IP temporário que aparece na tela."""
    ip = os.environ.get("BOOT_IP", "")
    if not ip:
        print("\nLigue a máquina pelo pendrive. O IP aparece no topo da tela dela.")
        ip = ask("Qual é o IP? ", "BOOT_IP=192.168.1.37")
    check_ip(ip)
    step(f"Procurando a máquina {ip}")
    boot = Node(ip)
    if not boot.is_waiting_for_install():
        raise InstallError(
            f"Não consegui falar com a máquina {ip}. Confira se:\n"
            "  - ela foi ligada pelo pendrive do Talos e está com o cabo de rede conectado;\n"
            "  - o IP é o que aparece na tela dela;\n"
            "  - o seu computador está na mesma rede;\n"
            "  - a instalação já não começou: nesse caso, espere um minuto e rode de novo;\n"
            f"  - se ela já tinha Talos instalado, o cofre {VAULT.name} original está na pasta."
        )
    print("Encontrada, pronta para instalar.")
    return boot


def run_topf(args):
    """Roda o Topf na pasta talos/ do repositório do cluster, com as chaves do cofre."""
    if not {"--help", "-h", "--version"} & set(args or ["--help"]):
        if not (TOPF_FOLDER / "topf.yaml").exists():
            raise InstallError('Falta a pasta com o topf.yaml. Rode o docker com -v "CAMINHO/home-cluster/talos:/talos:ro"')
        if not VAULT.exists():
            raise InstallError(f"Falta o cofre {VAULT.name} na pasta do cluster.")
        open_vault()
        os.environ["TALOS_SECRETS"] = str(SECRETS)  # lido pelo topf-segredos
        os.chdir(TOPF_FOLDER)
    os.execvp("topf", ["topf", *args])


def main():
    if not CLUSTER.is_dir():
        raise InstallError('Falta a pasta do cluster. Rode o docker com -v "${PWD}/clusters/home:/cluster"')
    os.umask(0o077)  # os arquivos gerados contêm segredos
    GENERATED.mkdir(exist_ok=True)
    try:
        rename_old_vault()
        settings = load_settings()
        node = find_installed(settings)
        if node:
            print("Esta máquina já foi configurada por este cluster. Continuando de onde parou,")
            print("sem apagar nada e sem alterar a configuração dela.")
        else:
            install(find_booted(), settings)
            node = Node(settings["NODE_IP"])

        wait_installed(node)
        start_kubernetes(node)

        step("Pronto! Seu Kubernetes está no ar.")
        print(run("kubectl", "get", "nodes"), end="")
        print(f"""
  IMPORTANTE: copie {VAULT.name} para um lugar fora deste computador e anote a
  senha dele. Sem os dois, você pode perder o acesso de administrador à máquina.

  O acesso ao cluster está em generated/kubeconfig. Ele não é cifrado: não compartilhe.""")
        warn_plain_files()
    finally:
        fix_owner()


if __name__ == "__main__":
    # "docker run ... kubectl get nodes" e "docker run ... talosctl ..." também funcionam
    if sys.argv[1:2] in (["kubectl"], ["talosctl"]):
        os.execvp(sys.argv[1], sys.argv[1:])
    try:
        if sys.argv[1:2] == ["topf"]:
            run_topf(sys.argv[2:])
        if sys.argv[1:]:
            raise InstallError(f"Comando desconhecido: {sys.argv[1]}. Rode sem argumentos para instalar.")
        main()
    except InstallError as error:
        sys.exit(f"\nERRO: {str(error).rstrip()}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nInterrompido. Rode o mesmo comando para continuar.")
