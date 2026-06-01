# Freela Scraper

Bot em Python para buscar oportunidades remotas de programacao com foco em
Python, freela e contrato. Ele usa fontes publicas com API/RSS, filtra por
palavras-chave, remove vagas senior por padrao, deduplica resultados, salva
historico em SQLite e exporta JSON/CSV.

## Fontes

- Remotive API
- Remote OK API
- We Work Remotely RSS
- Himalayas Remote Jobs API
- Workana busca publica de projetos

## Como rodar

```powershell
python scraper.py run
```

Modo mais rigido, exibindo apenas vagas com sinal claro de freela/contrato:

```powershell
python scraper.py run --strict-freelance
```

Por padrao o scraper usa `--level below-senior`, ou seja, remove vagas Senior,
Lead, Staff, Principal, Architect e similares.

Para mirar um nivel especifico:

```powershell
python scraper.py run --strict-freelance --level junior
python scraper.py run --strict-freelance --level mid
python scraper.py run --strict-freelance --level entry
```

Para voltar a mostrar todos os niveis:

```powershell
python scraper.py run --strict-freelance --level any
```

Filtrar por pais quando a fonte suportar:

```powershell
python scraper.py run --country BR
```

Buscar termos especificos:

```powershell
python scraper.py run --keywords "python,django,fastapi,scraping,automation"
```

Rodar em loop a cada 6 horas:

```powershell
python scraper.py watch --interval-minutes 360
```

Os arquivos gerados ficam em `data/`:

- `data/jobs.sqlite`: historico e deduplicacao
- `data/latest_jobs.json`: ultima busca em JSON
- `data/latest_jobs.csv`: ultima busca em CSV

## Alertas no Telegram

Crie um bot no Telegram e defina as variaveis de ambiente:

```powershell
$env:TELEGRAM_BOT_TOKEN="seu-token"
$env:TELEGRAM_CHAT_ID="seu-chat-id"
python scraper.py run --notify
```

O bot so envia mensagens quando encontrar vagas novas no banco local. Se voce
usar `--no-save`, ele nao consegue diferenciar novas de repetidas.

## Alertas por e-mail

Edite `data/.env` com os dados do seu SMTP:

```powershell
notepad data\.env
```

Exemplo para Gmail: use `smtp.gmail.com`, porta `587`, `EMAIL_USE_TLS=true` e
uma senha de app no campo `EMAIL_SMTP_PASSWORD`.

Depois rode:

```powershell
python scraper.py run --strict-freelance --level below-senior --email
```

Variaveis usadas:

- `EMAIL_SMTP_HOST`
- `EMAIL_SMTP_PORT`
- `EMAIL_USE_TLS`
- `EMAIL_USE_SSL`
- `EMAIL_SMTP_USER`
- `EMAIL_SMTP_PASSWORD`
- `EMAIL_FROM`
- `EMAIL_TO`

## GitHub Actions

O workflow esta em `.github/workflows/scrap.yml` e roda a cada 6 horas, alem de
permitir execucao manual pela aba Actions.

Cadastre estes secrets no repositorio:

- `EMAIL_SMTP_HOST`
- `EMAIL_SMTP_USER`
- `EMAIL_SMTP_PASSWORD`
- `EMAIL_FROM`
- `EMAIL_TO`

Por padrao o workflow usa porta `587`, TLS ligado, modo freela estrito e remove
vagas senior:

```powershell
python scraper.py run --strict-freelance --level below-senior --email --max-results 30
```

Para scripts agendados que nao devem falhar quando nenhuma vaga aparecer:

```powershell
python scraper.py run --strict-freelance --level below-senior --email --allow-empty
```

## Fontes especificas

Listar fontes:

```powershell
python scraper.py sources
```

Rodar so uma fonte:

```powershell
python scraper.py run --source remotive
python scraper.py run --source workana
```

Voce pode repetir `--source`:

```powershell
python scraper.py run --source remotive --source himalayas
```

## Observacoes

- O scraper usa APIs/RSS publicos quando disponiveis. No Workana, ele le o
  JSON inicial exposto na pagina publica de busca de projetos.
- Algumas fontes exigem atribuicao/link de volta. Por isso o resultado sempre
  mantem a fonte e o link original.
- A busca nao substitui candidatura manual: ela serve para descobrir boas
  pistas rapidamente.

## Testes

```powershell
python -m unittest discover -s tests
```
