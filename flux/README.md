# Flux: o cluster que se configura pelo Git

Cria um repositório **privado** no seu GitHub e instala o [Flux](https://fluxcd.io/) no cluster. Depois disso, o que estiver no repositório é aplicado sozinho, inclusive senhas, que ficam cifradas.

## Do que você precisa

- Um cluster funcionando, com o `generated/kubeconfig` na pasta dele (veja [talos/README.md](../talos/README.md))
- Uma conta no [GitHub](https://github.com/signup)
- Docker, no mesmo computador em que instalou o cluster

## Instale

Na pasta deste repositório (no Windows, use o **PowerShell**):

```
docker build --pull -t homelab-flux flux
docker run --rm -it -v "${PWD}/clusters/home:/cluster" homelab-flux
```

O instalador vai:

1. pedir a senha do cofre `secrets.kdbx`, criada na instalação do Talos (sem um cofre, ele cria um);
2. mostrar um código para você entrar no GitHub pelo navegador;
3. perguntar o nome do repositório (basta apertar Enter para usar `home-cluster`);
4. criar a chave que cifra os segredos e guardá-la no cofre e no cluster;
5. criar o repositório e enviar os arquivos do cluster;
6. instalar o Flux e conferir se ele está lendo o repositório.

**No fim, copie de novo o `secrets.kdbx` para fora deste computador:** ele agora tem também a chave dos segredos.

Se algo falhar, rode o mesmo comando de novo.

## O que vai para o GitHub

| Arquivo | Vai? |
|---|---|
| `cluster.env` | sim |
| `.sops.yaml` (só a chave pública) | sim |
| `secrets.kdbx` (cofre cifrado) | **não**: guarde uma cópia fora deste computador |
| `generated/` (acessos de administrador) | **não** |
| `flux/`, `platform/`, `apps/` | sim |

## Como usar

A pasta `clusters/home` passa a ser uma cópia do repositório novo. Altere os arquivos, faça commit e push **dentro dela**, e o Flux aplica em até alguns minutos. Para acompanhar:

```
docker run --rm -v "${PWD}/clusters/home:/cluster" homelab-flux flux get kustomizations
```

Se você usa o GitHub por SSH, troque o endereço do repositório:

```
git -C clusters/home remote set-url origin git@github.com:SEU-USUARIO/home-cluster.git
```

## Senhas e outros segredos

Nunca envie uma senha aberta. Dê ao arquivo um nome terminado em `.sops.yaml`, como `clusters/home/apps/exemplo.sops.yaml`:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: exemplo
  namespace: default
stringData:
  senha: minha-senha
```

Cifre **antes do commit** e inclua o arquivo em `resources`, no `kustomization.yaml` da pasta:

```
docker run --rm -v "${PWD}/clusters/home:/cluster" homelab-flux sops encrypt --in-place apps/exemplo.sops.yaml
```

O Flux decifra ao aplicar. Para ver ou alterar o conteúdo, use a senha do cofre (o editor é o `vi`):

```
docker run --rm -it -v "${PWD}/clusters/home:/cluster" homelab-flux sops edit apps/exemplo.sops.yaml
```

A chave é do [age](https://github.com/FiloSottile/age), do tipo híbrido: combina ML-KEM-768, resistente a computadores quânticos, com X25519. A parte privada fica no cofre, na entrada *SOPS*, e no Secret `sops-age` do cluster. **Sem ela, os segredos do repositório não podem ser recuperados.** Se você recriar o cluster, rode o instalador com o mesmo cofre: ele reinstala a mesma chave.

## Sobre o acesso ao GitHub

O cluster recebe só uma chave de leitura deste repositório. O seu login fica na memória do container e some quando ele termina. **Não remova *GitHub CLI* dos [Aplicativos autorizados](https://github.com/settings/applications):** o GitHub apagaria junto a chave de leitura, e o Flux pararia de receber mudanças. Se isso acontecer, rode o instalador de novo.

## Passar tudo pelo comando

| Variável | Para que serve |
|---|---|
| `REPO` | nome do repositório, ou `organização/nome`. Se ele já existir, é usado sem perguntar |
| `GH_TOKEN` | token do GitHub, para não precisar do navegador |
| `KDBX_PASSWORD` | senha do cofre; prefira digitá-la, porque pelo comando ela fica no histórico do terminal |
