# fusion360-mcp

Deixa o Claude Code controlar o Fusion 360: executa Python dentro da sessão
em andamento, com a API completa disponível para criar geometria, ler
dimensões e percorrer a timeline.

*[Read in English](README.md)*
[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/artapo)

```python
result = snapshot()
# doc: rolamento.f3d  [mm]  sketches:7  timeline:16
# bodies: 11
#   anel_externo_flangeado   173.978 mm3  17x17x4.6  faces:10
#   esfera x7                  2.572 mm3  1.7x1.7x1.7  faces:1
```

## Novidades

As mais recentes vêm primeiro. Para atualizar, feche o Fusion e rode
`uvx fusion360-mcp@latest install`, que substitui o add-in e a skill.

### 0.2.0 (04/12/2026)

- **Montagens pesadas não travam mais a ponte.** Toda chamada lia o
  histórico inteiro antes de rodar, e numa montagem cada entrada custa mais
  quanto maior o modelo: uma chamada que não fazia nada levava de 0,36 a
  1,8 s com 470 a 550 ocorrências. Agora leva 20 a 30 ms.
- **Timeout não executa o trabalho duas vezes.** Uma chamada que ainda não
  tinha começado quando o cliente desistiu é cancelada; uma que já estava
  rodando avisa ("Do NOT retry") e o resultado vem na resposta seguinte. O
  `fusion_eval` aceita um `timeout` opcional (segundos, de 1 a 600, padrão
  60) para operações longas.
- **O servidor não cai mais.** Entrada inválida, resposta cortada ou erro
  interno recebem resposta em vez de derrubar o processo; quando o Fusion
  não responde, a mensagem diz se a thread principal está ocupada ou se o
  add-in sumiu. Código em UTF-8 (nomes com acento) passa intacto pelo stdio
  no Windows. Chamadas de um segundo ou mais informam o tempo, como
  `[1303 ms]`.
- **Sem caixa de OK ao abrir o Fusion.** Com "Run on Startup" o add-in
  mostrava uma caixa modal que segurava o Fusion até alguém clicar; a linha
  agora vai para o painel Text Commands. Falha ao subir continua aparecendo.
- **`undo()` por sessão e exato**: apaga as entradas que aquela chamada
  criou, mesmo com outro trabalho por cima, e nunca desfaz a chamada de
  outra sessão do Claude Code. Uma chamada que volta o marcador e insere
  features agora é revertida ou desfeita com precisão.
- **O `snapshot()` descreve montagens**: ocorrências agrupadas por
  componente com número de instâncias, corpos e tamanho, juntas e contagem
  de fixas e ocultas. Antes uma montagem aparecia como `bodies: 0`. Com
  limite: 40 linhas de componentes e as 200 entradas mais recentes do
  histórico.
- Skill: adiar o cálculo do sketch ao criar muitas entidades (cerca de 9x
  em 100 círculos), documentos de peça e de montagem no 2707, fechar
  documentos com segurança, `MeasureResults` e interferência, parâmetros
  de usuário em mm e uma seção sobre montagens pesadas.

### 0.1.3 (18/11/2026)

- **API do Fusion de outubro de 2026 (2706).** A skill passou a cobrir o que
  mudou: membros aposentados, removidos e renomeados, com seus substitutos;
  regras e overrides de sheet metal; configuration rules; os membros novos de
  `View` nas drawings; e a criação de drawings por código. As notas de sheet
  metal e de drawings foram conferidas num Fusion 2706 em execução.
- O índice da API foi gerado de novo a partir da documentação da Autodesk
  (1981 classes e enums, contra 1832 antes), e os guias oficiais de Sheet
  Metal e de Configuration Rules entraram nas referências da skill.
- O `snapshot()` agora lista os corpos de malha, com tamanho, número de
  triângulos e se estão ocultos. Antes, um STL importado não aparecia nele.
- Skill: em qual componente uma flange de chapa vai parar ([#14](https://github.com/artapo/fusion360-mcp/pull/14)) e como o
  `addExistingComponent` combina a matriz com a da primeira ocorrência ([#15](https://github.com/artapo/fusion360-mcp/pull/15)).

### 0.1.2 (08/11/2026)

- O rollback age no documento que a chamada alterou, funciona com o marcador
  no meio da timeline e não quebra mais quando a chamada fecha o documento em
  que começou.
- Skill: armadilhas da API de drawings e quatro notas enviadas por
  [ArnaudUnreal](https://github.com/ArnaudUnreal): o sentido da extrusão em
  cada plano de origem, cotas a partir do ponto de origem, como fazer a
  quantidade de features seguir um parâmetro e o proxy faltando que aparece
  como "Invalid entity".

### 0.1.1 (04/09/2026)

- Corrigidos o rollback e o undo, inclusive o rollback em documento vazio.
- Novo auxiliar `api()`, que lista os métodos e as assinaturas de um objeto.
- Skill: orientação dos planos de sketch, `participantBodies`, nomes
  acentuados e aparências.

### 0.1.0 (04/09/2026)

- Primeira versão, com o servidor MCP, o add-in do Fusion, `snapshot()`,
  `screenshot()`, `undo()` com rollback automático, a skill `fusion360-api` e
  o instalador via `uvx`.

## Instalação

```bash
uvx fusion360-mcp install
```

Instala as três partes: o add-in dentro do Fusion, a skill `fusion360-api`
em `~/.claude/skills/` e a entrada MCP no Claude Code.

Depois, no Fusion: **Utilities → ADD-INS → Add-Ins**, selecione
"Claude MCP" e clique **Run**. Marque *Run on Startup* para não ter de
repetir isso na próxima vez. O add-in precisa estar em execução para a ponte
responder.

```bash
uvx fusion360-mcp status      # o que está instalado onde
uvx fusion360-mcp uninstall   # remove tudo
```

Feche o Fusion antes de instalar, porque ele mantém os arquivos do add-in
abertos. O instalador detecta essa situação e avisa você, em vez de corromper
a cópia.

## Requisitos

- Fusion 360 (Windows ou macOS), versão **2704.1.36 ou mais nova** — é a mais
  antiga em que foi verificado. Anteriores não foram testadas, o que não
  significa que não funcionem. A API muda entre versões: o
  `TimelineObject.deleteObject`, por exemplo, não existe antes da ~2705, então
  a ponte usa `entity.deleteMe()` no undo e no rollback. Veja a sua com
  `result = app.version`.
- Claude Code
- Python 3.9+

Não há dependências de execução: o servidor MCP fala JSON-RPC usando apenas a
biblioteca padrão.

## Como funciona

O Fusion só aceita chamadas de API na thread principal. O add-in sobe um
servidor HTTP numa thread de fundo e entrega cada requisição à thread
principal por um `CustomEvent`; a thread HTTP fica bloqueada até o resultado
voltar.

```
Claude Code  --stdio-->  server.py  --HTTP:8766-->  add-in  -->  Fusion
```

As requisições levam um token de portador guardado em
`~/.claude-fusion-secret`, criado no primeiro uso. Sem ele, qualquer processo
local poderia executar Python na sua sessão do Fusion.

## A ferramenta

`fusion_eval` recebe código Python e devolve o que estiver em `result`.
`adsk`, `app`, `ui`, `design` e `root` já vêm ligados, além de quatro
auxiliares:

| | |
|---|---|
| `snapshot()` | Estado do modelo em texto compacto. Corpos idênticos são reduzidos a uma linha só, de modo que um padrão de 50 instâncias custa o mesmo que um corpo. |
| `screenshot(w, h, view)` | Renderiza o viewport e devolve a imagem na própria resposta. Custa caro (~10k tokens); prefira `snapshot()` quando o que importa são os números. |
| `undo()` | Desfaz a última chamada desta sessão que adicionou entradas na timeline. Um nível só. Uma chamada que levanta exceção é revertida automaticamente. |
| `api(obj, grep)` | Lista os métodos, as assinaturas e as propriedades de um objeto, com filtro opcional. Sai mais barato do que chutar uma assinatura e ler o erro. |

## A skill

O pacote também instala a skill `fusion360-api`, que documenta as armadilhas
da API: unidades internas em centímetros e radianos, assinaturas que mudam
conforme a feature, nomes de material que seguem o idioma da interface. Cada
seção nasceu de um erro real.

A skill é a parte que se acumula com o tempo. O código se escreve uma vez; as armadilhas
continuam aparecendo, e cada uma que alguém anota é uma hora que ninguém
depois vai perder.

## Achou uma armadilha? Mande de volta

**Se a API surpreendeu você, isso vale um PR.** Um método cujo nome real é
diferente do óbvio, uma assinatura que muda conforme a feature, uma operação
que falha em silêncio, um valor que só funciona numa unidade — é exatamente
o que pertence à skill, e é o tipo de coisa que documentação nenhuma lista,
porque só aparece na prática.

A régua é baixa de propósito. Você não precisa consertar nada nem escrever
bem:

- **Duas chamadas bastam** — a que falhou e a que funcionou. Cole a saída
  real do `fusion_eval`, com a mensagem de erro; é por ela que alguém vai
  procurar ao bater na mesma parede.
- **Diga o que você estava construindo.** O contexto separa a armadilha
  geral do acidente isolado, e costuma ser a diferença entre uma nota que
  ajuda e uma que confunde.
- **Um PR por achado.** Achados sem relação entre si, em branches separadas,
  são revisados mais rápido e não travam um ao outro.
- **Correção vale mais que acréscimo.** Se algo na skill está errado ou
  ficou desatualizado, apontar isso vale mais que uma seção nova: uma skill
  que descreve a ferramenta errado é pior que uma incompleta. Avise no título
  do PR e ele é revisado primeiro.

O arquivo é `src/fusion360_mcp/skill/SKILL.md`; as regras completas estão no
topo dele. **A skill é escrita em inglês**, para que contribuidores de
qualquer lugar consigam mantê-la.

Está em dúvida se vale reportar? Abra o PR assim mesmo. Decidir é trabalho
do mantenedor, e uma armadilha não reportada custa à próxima pessoa a mesma
hora que custou a você.

## Contribuindo com código

```bash
git clone https://github.com/artapo/fusion360-mcp
cd fusion360-mcp
python test_mcp_server.py    # passa com o Fusion aberto ou fechado
```

O teste roda sem o Fusion instalado: aceita tanto a resposta real quanto
"Cannot reach Fusion". O CI o executa em Linux, macOS e Windows.

## Licença

[Apache 2.0](LICENSE) — tão permissiva quanto a MIT, com uma concessão
explícita de patentes que protege tanto quem usa quanto quem contribui.

Fusion 360 é marca da Autodesk, Inc. Este projeto não é afiliado à Autodesk
nem endossado por ela.
