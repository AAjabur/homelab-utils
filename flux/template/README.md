# Cluster

Tudo o que roda neste cluster. O Flux lê este repositório e aplica as mudanças sozinho, em poucos minutos.

| Pasta | O que tem |
|---|---|
| `flux/` | configuração do Flux e a ordem em que as outras pastas são aplicadas |
| `platform/` | o que os aplicativos precisam: rede, armazenamento, segredos |
| `apps/` | os aplicativos, aplicados depois da plataforma |

Para adicionar algo, crie o arquivo na pasta certa e inclua-o em `resources`, no `kustomization.yaml` dela.

Segredos só entram aqui cifrados com o SOPS, em arquivos terminados em `.sops.yaml`.
