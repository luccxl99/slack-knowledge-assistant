# Slack Knowledge Assistant

Assistente no Slack que responde perguntas de colaboradores (por DM ou menção) com base na
documentação interna da empresa, usando **Gemini** para entender a pergunta e redigir a resposta,
**Vertex AI Search** para o índice em Google Sites e a **Drive API** para os documentos de uma pasta.

A resposta é gerada apenas com o conteúdo recuperado, chega em DM com as fontes no rodapé e cada
interação é registrada no BigQuery.

> Projeto construído para uso interno. Esta versão é um recorte para portfólio: sem dados, IDs ou
> credenciais de nenhum ambiente real. Toda a configuração vem de variáveis de ambiente.

## Destaques técnicos

- **Fonte de verdade restrita a uma pasta do Drive.** A Drive API não filtra por ancestral, então o
  worker lista a árvore de pastas uma vez (cache de 10 min) e consulta em lotes de 30 pastas, em
  paralelo. Se a listagem falhar, a busca no Drive é ignorada: nunca amplia para o Drive inteiro.
- **Catálogo de documentos para achar nomes curtos.** Busca por palavra-chave perde documentos como
  "Férias" dentro de `Recursos Humanos`. O worker monta um catálogo com `caminho / nome` de cada
  documento e o Gemini escolhe os mais prováveis pelo nome e pelo caminho das pastas.
- **Pipeline de recuperação em camadas** com prioridade explícita (documento pedido, linkado no
  índice, escolhido pelo catálogo, busca por palavra-chave, trechos do índice) e prompt alinhado a
  essa ordem para reduzir alucinação.
- **Planejamento de busca com LLM:** reescreve a pergunta usando o histórico, separa perguntas
  distintas em buscas curtas e identifica documentos citados pelo título.
- **Webhook rápido e processamento assíncrono:** o receptor valida a assinatura do Slack, deduplica
  eventos e publica no Pub/Sub em milissegundos; o worker faz o trabalho pesado.
- **Formatação para Slack:** conversão de markdown para mrkdwn, divisão em blocos dentro do limite de
  caracteres e fontes clicáveis.

## Arquitetura

```
Slack → Receptor (Cloud Run) → Pub/Sub → Worker (Cloud Run) → DM no Slack
                                            │   ├─ Vertex AI Search (engine do Google Sites / índice)
                                            │   ├─ Drive API (pasta de documentos)
                                            │   ├─ Gemini (planejamento, escolha de documentos, resposta)
                                            │   └─ BigQuery (log das interações)
```

| Pasta | Função |
|---|---|
| `receptor/` | Valida a assinatura do Slack, responde ao `url_verification` e publica a mensagem no tópico `slack-questions`. Deduplica por `ts`. |
| `worker/` | Processa a pergunta: identidade, planejamento, recuperação, geração, resposta no Slack e log. |
| `auth/` | `get_token.py`: gera o refresh token OAuth e o grava no Secret Manager. |
| `infra/` | Scripts de deploy e de criação da tabela do BigQuery. |
| `tests/` | Testes da assinatura do Slack e da restrição por pasta. |

## Como uma pergunta é respondida

Código em `worker/main.py` (`handle_question` e `gather_context`).

1. **Identidade** (`identity_client.py`): resolve o e-mail do usuário via `users.info` e recusa quem não for do `WORKSPACE_DOMAIN`.
2. **Planejamento** (`gemini_client.plan_query`): com o histórico recente, reescreve a mensagem de forma independente, gera até 3 buscas curtas (uma por pergunta distinta) e lista títulos de documentos citados pelo usuário.
3. **Recuperação**, em paralelo:
   - **Índice**: busca no engine do Google Sites no Vertex AI Search (só trechos das páginas).
   - **Drive**: busca por palavra-chave (`fullText`) dentro da pasta, em todas as palavras e, se nada vier, em qualquer uma.
   - **Catálogo da pasta**: o Gemini escolhe até 4 documentos pelo nome e pelo caminho das pastas.
   - **Linkados no índice**: o Gemini extrai dos trechos do índice os nomes dos documentos citados, e eles são procurados na pasta por título.
4. **Montagem do contexto** (`DocSearch.assemble`): remove duplicatas e baixa o texto completo dos documentos (Docs, Slides, Sheets e `.docx`), até 8 documentos e 15.000 caracteres cada. Prioridade:
   1. documento pedido pelo usuário;
   2. documento linkado no índice;
   3. documento escolhido pelo catálogo;
   4. documento achado pela busca por palavra-chave;
   5. páginas do índice (trechos, apenas complementares).
5. **Resposta** (`gemini_client.generate_grounded_answer`): o prompt manda basear a resposta nos documentos, usar o índice só para completar e, em conflito, dar razão ao documento. Sem contexto, responde que não encontrou.
6. **Entrega** (`slack_format.py`): converte markdown em mrkdwn, divide em blocos de até 2.900 caracteres e posta em DM com até 3 fontes.
7. **Log** (`bigquery_logger.py`): grava pergunta, e-mail, títulos das fontes e resposta. Falha no log não afeta a resposta.

Memória de conversa: 4 turnos por usuário por 15 minutos, em memória da instância.

### Restrição à pasta

Com `DRIVE_FOLDER_ID` definido, todo acesso ao Drive passa pela Drive API filtrando pelas pastas da
árvore (`worker/search_client.py`). O engine do Vertex AI Search para Drive (`DRIVE_ENGINE_ID`) só é
usado quando a variável **não** está definida.

## Configuração

Copie `worker/env.example.yaml` para `worker/env.yaml` (ignorado pelo git) e preencha.

| Variável | Uso |
|---|---|
| `PROJECT_ID` | Projeto GCP (obrigatória). |
| `WORKSPACE_DOMAIN` | Domínio de e-mail aceito. |
| `SITES_ENGINE_ID` | Engine do Vertex AI Search para o Google Sites. Vazio desliga a busca no índice. |
| `DRIVE_FOLDER_ID` | Pasta raiz de documentos. Define a restrição descrita acima. |
| `DRIVE_ENGINE_ID` | Engine do Drive no Vertex AI Search. Só é usado sem `DRIVE_FOLDER_ID`. |
| `OAUTH_TOKEN_SECRET` | Secret com o refresh token OAuth (padrão `vertex-search-oauth-token`). |
| `GEMINI_MODEL` | Modelo do Gemini (padrão `gemini-2.5-flash`). |
| `BQ_DATASET`, `BQ_TABLE` | Destino do log (padrões `slack_assistant`, `interactions`). |

Secrets no Secret Manager: `slack-signing-secret` (receptor), `slack-bot-token`, `gemini-api-key` e
`vertex-search-oauth-token` (worker).

### Permissões e acesso

O worker acessa o índice e o Drive com o **refresh token OAuth de uma conta única**, gerado por
`auth/get_token.py` (escopos `cloud-platform` e `drive.readonly`). O bot enxerga o que essa conta
enxerga, e não as permissões de cada usuário; o e-mail do usuário serve para validar o domínio e
para o log.

### Pré-requisitos

1. App do Slack com Bot Token, Signing Secret e Events API apontando para o receptor (eventos `message.im` e `app_mention`).
2. Data store e engine do Vertex AI Search para o Google Sites.
3. Pasta de documentos no Drive acessível à conta do token OAuth.
4. Tópico Pub/Sub `slack-questions` com push para o worker.
5. Tabela do BigQuery criada por `infra/setup_bigquery.sh`.

## Deploy

```bash
export PROJECT_ID=<projeto-gcp> WORKSPACE_DOMAIN=<dominio>
export SITES_ENGINE_ID=<engine-do-sites> DRIVE_FOLDER_ID=<id-da-pasta>

./infra/setup_bigquery.sh   # uma vez
./infra/deploy.sh
```

O workflow `.github/workflows/deploy.yml` roda os testes em todo push e pull request. O deploy só
roda se o repositório tiver a variável `GCP_PROJECT_ID` e os secrets `WORKLOAD_IDENTITY_PROVIDER` e
`DEPLOYER_SERVICE_ACCOUNT`.

## Diagnóstico pelos logs do worker

| Linha | O que mostra |
|---|---|
| `Plano: pergunta=... buscas=... títulos=...` | Como o planejamento reescreveu a pergunta. |
| `Pasta <id>: N pastas (incluindo subpastas)` | A árvore foi listada (quando o cache expira). |
| `Catálogo: N documentos` / `Catálogo escolheu: [...]` | Tamanho do catálogo e documentos escolhidos pelo nome e caminho. |
| `Contexto final: [(origem, título), ...]` | Exatamente o que o Gemini recebeu, em ordem. Origens: `cited`, `index_link`, `catalog`, `drive`, `index`. |
| `Falha ao listar a pasta do Drive...` | A conta do token provavelmente não tem acesso à pasta. |

## Limitações conhecidas

- A busca por palavra-chave do Drive é textual, não semântica. O catálogo cobre os documentos de nome curto, mas o conteúdo só é achado se as palavras da busca aparecerem nele.
- No máximo 8 documentos são lidos por inteiro por pergunta, com até 15.000 caracteres cada. O catálogo envia ao Gemini no máximo 2.000 documentos.
- Tipos lidos: Google Docs, Slides, Sheets e `.docx`. PDFs, áudio e vídeo são ignorados.
- A busca por título é estrita: exige todas as palavras (de 3+ letras) no nome do arquivo.
- Histórico e deduplicação ficam em memória da instância do Cloud Run.
- Cada pergunta faz de 3 a 4 chamadas ao Gemini: planejamento, escolha pelo catálogo, resposta e, quando há páginas do índice, a extração dos títulos linkados.

## Testes

```bash
pip install pytest -r worker/requirements.txt -r receptor/requirements.txt
pytest tests/
```

- `tests/test_slack_signature.py`: validação da assinatura do Slack.
- `tests/test_folder_scope.py`: árvore de pastas, caminhos, catálogo, restrição da busca à pasta e lotes de consulta.
