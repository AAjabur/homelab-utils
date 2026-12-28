# Kubernetes em casa com Talos

Transforma um PC em um servidor Kubernetes. No fim, `kubectl get nodes` mostra a máquina como `Ready`.

> ⚠️ **O disco escolhido será totalmente apagado.** Copie antes tudo o que quiser guardar.

## Do que você precisa

- Um PC para virar servidor (Intel ou AMD de 64 bits, com pelo menos 2 GB de memória e 10 GB de disco), ligado ao roteador **por cabo** e com monitor e teclado durante a instalação
- Um pendrive, que também será apagado
- O seu computador, na mesma rede, com [Docker](https://docs.docker.com/get-started/get-docker/) e este repositório baixado

## 1. Prepare o pendrive

1. Instale e abra o [balenaEtcher](https://etcher.balena.io/).
2. Clique em *Flash from URL* e cole este endereço, que sempre traz a versão estável mais recente do Talos:

   ```
   https://github.com/siderolabs/talos/releases/latest/download/metal-amd64.iso
   ```

3. Escolha o pendrive e clique em *Flash*.

## 2. Ligue o PC pelo pendrive

1. Com o pendrive e o cabo de rede conectados, ligue o PC e aperte várias vezes a tecla do menu de boot (geralmente `F12`, `F11`, `F8` ou `Esc`).
2. Escolha o pendrive.
3. Espere a tela do Talos aparecer e **anote o IP** mostrado no topo, algo como `192.168.1.37`. Ele é temporário.

Nada foi apagado até aqui: o Talos está rodando só na memória.

**Não iniciou pelo pendrive?** Entre na BIOS (geralmente `Del` ou `F2`) e desative o *Secure Boot*.

## 3. Instale

No seu computador, abra um terminal na pasta deste repositório. No Windows, use o **PowerShell**.

Prepare o instalador:

```
docker build --pull -t homelab-talos talos
```

Crie a pasta do cluster e rode o instalador, trocando o IP pelo que você anotou:

```
mkdir -p clusters/home
docker run --rm -it -v "${PWD}/clusters/home:/cluster" -e BOOT_IP=192.168.1.37 homelab-talos
```

O instalador vai:

1. mostrar os discos do PC e perguntar em qual instalar;
2. sugerir um IP fixo livre na sua rede, como `192.168.1.250` (basta apertar Enter);
3. pedir que você retire o pendrive e digite `APAGAR`;
4. pedir que você crie uma senha para o cofre com as chaves do cluster;
5. instalar tudo e avisar quando estiver pronto.

Se algo falhar ou você fechar o terminal no meio, rode o mesmo comando de novo: ele continua de onde parou.

## 4. Confira e guarde os segredos

```
docker run --rm -v "${PWD}/clusters/home:/cluster" homelab-talos kubectl get nodes
```

Os arquivos ficam em `clusters/home/`:

| Arquivo | O que é | Vai para o Git? |
|---|---|---|
| `cluster.env` | nome, IP e disco escolhidos | sim |
| `secrets.kdbx` | chaves do cluster, cifradas com a sua senha | **não** |
| `generated/kubeconfig` | acesso ao Kubernetes | **não** |
| `generated/talosconfig` | acesso ao Talos | **não** |

**Copie o `secrets.kdbx` para fora deste computador e anote a senha em papel.** Sem os dois, você pode perder o acesso de administrador ao PC. Ele abre no [KeePassXC](https://keepassxc.org/), com as chaves nos anexos da entrada *Talos*. Em versões antigas ele se chamava `talos.kdbx`; o instalador o renomeia sozinho.

O `talosconfig` e o `kubeconfig` ficam abertos porque os comandos precisam deles. Eles expiram em 1 ano; para renová-los, rode o instalador de novo.

## Próximo passo

Coloque o cluster sob controle do Git: [flux/README.md](../flux/README.md). É ele que cria o repositório onde os arquivos marcados com "sim" ficam guardados.

## Passar tudo pelo comando

Cada `-e` responde uma pergunta. Com todos, o instalador não pergunta nada:

| Variável | Padrão | Para que serve |
|---|---|---|
| `BOOT_IP` | pergunta | IP temporário que aparece na tela do PC |
| `NODE_IP` | pergunta | IP fixo que o PC passa a usar |
| `CLUSTER_NAME` | `home` | nome do cluster |
| `NODE_HOSTNAME` | `cp-01` | nome do PC |
| `DISK` | pergunta | disco, como em `serial:S4ABC123` (o valor fica salvo em `cluster.env`) |
| `KDBX_PASSWORD` | pergunta | senha do cofre; prefira digitá-la, porque pelo comando ela fica no histórico do terminal |
| `CONFIRM_WIPE` | pergunta | `APAGAR` **apaga o disco sem perguntar** |

O que já está em `cluster.env` não precisa ser repetido; um `-e` tem prioridade sobre ele.

## Sobre o IP fixo

O instalador configura o IP no próprio PC, sem mexer no roteador, e antes confere se algum aparelho já o usa. Ele não enxerga aparelhos desligados nem a faixa que o roteador distribui. Se puder, escolha um IP fora dessa faixa, que aparece na página do roteador como *DHCP*.

No Windows e no Mac, a checagem usa apenas o ping, que alguns aparelhos ignoram.

Se você trocar de roteador e a rede mudar (por exemplo, de `192.168.1.x` para `192.168.0.x`), o PC ficará inacessível até ser reinstalado.

## Recriar ou criar outro cluster

- **Recriar no mesmo PC:** ligue pelo pendrive e rode o passo 3. O disco já estará escolhido. Se o Talos instalado impedir o boot pelo pendrive, escolha a opção de *reset* no menu de boot da ISO, que apaga a instalação atual.
- **Outro cluster:** crie uma pasta, como `clusters/outro`, e use-a no lugar de `clusters/home` nos comandos.

## Mudar a configuração depois

A configuração de uma máquina já instalada fica na pasta `talos/` do repositório do cluster, e o [Topf](https://postfinance.github.io/topf/latest/) a aplica. Ele já vem no `homelab-talos` e lê as chaves do `secrets.kdbx`.

Edite os arquivos e veja o que mudaria, sem alterar nada (troque o caminho pelo do seu `home-cluster`):

```
docker run --rm -it -v "${PWD}/clusters/home:/cluster:ro" -v "${PWD}/../home-cluster/talos:/talos:ro" homelab-talos topf apply --dry-run
```

Se a diferença for só a esperada, rode de novo sem `--dry-run`. Ele mostra a diferença outra vez e pede confirmação. O Topf avisa quando não há nada a mudar.

- **Confira sempre o IP e a placa de rede.** Um erro ali deixa a máquina inacessível pela rede.
- Trocar as versões no `topf.yaml` não atualiza a máquina com `apply`: veja como [atualizar o Talos](https://postfinance.github.io/topf/latest/upgrading-talos/) e o [Kubernetes](https://postfinance.github.io/topf/latest/kubernetes-upgrade/).
- O Topf precisa conhecer a versão do Talos em uso. A dele é fixada no `Dockerfile`, e os checksums ficam no `topf.sha256`.

## Limites

- Instala uma única máquina.
- O instalador não altera uma máquina já instalada. Para isso, veja [Mudar a configuração depois](#mudar-a-configuração-depois).
- O pendrive e o instalador precisam ser da mesma versão do Talos. Se saiu uma nova entre um passo e outro, o instalador avisa antes de apagar qualquer coisa: refaça os passos 1 e 3.

## Usar uma versão específica do Talos

A versão instalada fica anotada em `cluster.env`. Para repeti-la, em vez da mais recente, troque `latest/download` por `download/v1.15.0` no endereço da ISO e prepare o instalador assim:

```
docker build --pull --build-arg TALOS_RELEASE=download/v1.15.0 -t homelab-talos talos
```
