# Ordem e responsabilidades (ou, como resolver o problema do ovo e da galinha)

O meu objetivo nesse repositório é ter um ambiente 100% IAC e GitOps, se eu amanhã quiser criar outro cluster com a exata mesma configuração, deve ser extremamente fácil e replicável. Mas, para isso, é necessário dividir o provisionamento em diferentes etapas:

- Etapa de preparação de ambiente

## Etapa de preparação de ambiente (mais manual)

Aqui é como se fosse a "lista de ingredientes" de como ter o próprio home server parecido com o meu, o que será instalado em cada um desses ingredientes. Aqui nós iniciamos o kubernetes e a conexão de rede com nosso servidor, aqui vejo algumas opções:

- Computador local rodando algum OS com kubernetes instalado acessível localmente
- Computador local rodando algum OS com kubernetes acessível por SSH + usuário e senha
- Computador local rodando TalosOS acessível pela rede local
- Computador local rodando TalosOS acessível por netbird
- Computador na núvem rodando kubernetes e acessível por SSH

## Etapa de instalação de aplicativos

Aqui é onde os serviços do kubernetes começam a ser criados, mas existe também uma ordem na criação desses serviços:

### Serviços de rede

- Primeiro, instala-se o load balancer que será utilizado (se for em núvem, n precisa dissa parte)
- Depois instalamos serviços de VPN 

### Serviços de armazenamento

Um serviço que facilite lidar com volumes: Longhorn, NFS, etc

### Serviços gerais

Vaultwarden, etc

