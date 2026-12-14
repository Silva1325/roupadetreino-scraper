# roupadetreino-scraper

Recolha diária e cortês de preços de roupa de treino (mercado português), para um futuro site em **roupadetreino.pt**.

- Histórico de preços **por variante** (tamanho/cor), em SQLite, **sem duplicados**.
- Preços em **cêntimos inteiros** (as tabelas `STRICT` recusam floats).
- Imagens guardadas **só como URL**.
- **Filtro por loja**: só entra roupa de treino e afins. Cada produto fica marcado como **mulher, homem ou unissexo**.
- Cada dia é **selado** com um hash SHA-256 em cadeia e ancorado com **OpenTimestamps**.
- **Backups encriptados** com chave pública: a máquina que recolhe nunca tem a chave para os ler.

## Marcas

| Marca | Tipo | Estado |
|---|---|---|
| Alo Yoga | Shopify | ✅ funciona, com **preços PT em EUR** pela loja portuguesa (`market_path: /en-pt`) |
| YoungLA | Shopify | ✅ `eu.youngla.com`, preços PT em EUR: o `/products.json` responde 429, por isso lê o sitemap e os dados de cada página de produto (~928 páginas, ~1h40 por dia) |
| Gymshark | Shopify + Next.js | ✅ `eu.gymshark.com`, em EUR: o `/products.json` responde 403, por isso lê o sitemap e os dados `__NEXT_DATA__` de cada página (~2150 páginas, ~2 h por dia) |
| MyProtein | THG (plataforma própria) | ✅ myprotein.pt, preços PT em EUR: sitemap + dados schema.org de cada página (~1100 páginas, ~1 h por dia) |
| GASP | Centra + Next.js | ✅ preços PT em EUR, com **browser sem janela (Playwright)**: os tamanhos e o stock só aparecem depois de o JavaScript correr (~860 páginas, ~1h15 por dia) |
| Prozis | plataforma própria | ⛔ o `robots.txt` responde 403 a este scraper (13/12/2026), por isso não é recolhida |

## O que entra na base de dados

O site quer roupa (mulher e homem), meias, roupa interior desportiva, bonés/gorros/headbands, calçado, equipamento de treino (luvas, cintos, straps, joelheiras), sacos de ginásio, garrafas/shakers, toalhas e tapetes. Ficam de fora luxo, beleza, bem-estar, livros, cartões-presente, produtos internos/teste e suplementos.

Como cada loja dá nomes diferentes às categorias, as regras ficam no `config.yaml`, por loja (`include_categories`, `exclude_categories`, `skip_zero_price`). Os produtos que deixam de passar no filtro ficam inativos, não são apagados.

O sexo (`women`, `men`, `unisex`) é deduzido da categoria da loja, depois das etiquetas (tags) e, em último caso, do nome. Sem qualquer indicação (um boné, uma garrafa), fica `unisex`.

## Instalação (Windows, Python 3.14)

```powershell
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m playwright install chromium
```

O último comando descarrega o Chromium que o Playwright usa (só é preciso para a GASP).

Chaves dos backups (uma vez). Depois **tira a chave privada desta máquina** (gestor de passwords, pen USB):

```powershell
.venv\Scripts\python -m roupadetreino keygen --private C:\caminho\seguro\backup_private.key --public keys\backup_public.key
```

Os selos são ancorados com a biblioteca `opentimestamps` (já incluída no `requirements.txt`). Não é preciso o programa `ots`, que não arranca no Windows com Python 3.14. Se os calendários não responderem, a recolha continua e os selos ficam pendentes até correres `anchor`.

## Comandos

```powershell
.venv\Scripts\python -m roupadetreino init-db    # cria a base de dados
.venv\Scripts\python -m roupadetreino run        # recolha diária: scrape, selar, ancorar, backup
.venv\Scripts\python -m roupadetreino verify     # verifica todos os selos (ou --date AAAA-MM-DD)
.venv\Scripts\python -m roupadetreino anchor     # tenta de novo ancorar selos pendentes
.venv\Scripts\python -m roupadetreino backup     # backup encriptado imediato
.venv\Scripts\python -m roupadetreino restore data\backups\<ficheiro>.db.enc --private-key <chave> --to restaurado.db
```

`run` devolve código 0 se tudo correu bem e 1 se alguma loja, selo ou backup falhou (os detalhes ficam na tabela `runs`). Para correr todos os dias, agenda `run` no Agendador de Tarefas do Windows.

## Como funciona

```
config.yaml ─► orquestrador ─► scrapers (só recolhem e normalizam)
                    ├─► filtro da loja (o que entra) + sexo de cada produto
                    │
                    ├─► SQLite: products ─< variants ─< price_observations >─ runs
                    │                        product_images
                    ├─► selo do dia: snapshots/AAAA-MM-DD.vN.jsonl.gz + .seal (+ .ots)
                    └─► backup encriptado em backup.directory
```

- **Cortesia** (`roupadetreino/http.py`): um pedido de cada vez, pausa mínima por site com variação aleatória, `robots.txt` respeitado com as regras `*` e `$` (o leitor do Python ignorava-as; ver `roupadetreino/robots.py`), `Crawl-delay` respeitado. Novas tentativas para 5xx e erros de rede, com espera exponencial. Num 429 espera uma vez o que o site pede (`Retry-After`, em segundos ou como data) e, se o 429 voltar, deixa esse site em paz até à próxima recolha. Paragem imediata em 401/403. A verificação de certificados está sempre ligada.
- **Lojas em paralelo** (`roupadetreino/orchestrator.py`): as lojas são recolhidas ao mesmo tempo, uma thread por loja (até `http.parallel_sources`, por omissão 8). Cada loja tem o seu próprio cliente e continua a receber um pedido de cada vez, com a mesma pausa: só deixa de esperar pelas outras lojas. A recolha passa a durar o que dura a loja mais lenta (a Gymshark) em vez da soma de todas. A base de dados só é escrita pela thread principal, uma loja de cada vez, à medida que cada uma acaba. Com Ctrl+C todas param no pedido seguinte. `parallel_sources: 1` repõe o comportamento antigo (uma loja depois da outra). Cada loja pode ainda ter a sua própria pausa (`min_delay_seconds` e `jitter_seconds` na loja, nunca abaixo de 1s); a Gymshark, a MyProtein e a GASP usam 2s + 0 a 1s, e a recolha fica em cerca de 2 horas. O `Crawl-delay` do `robots.txt` do site ganha sempre.
- **Moeda confirmada** (`roupadetreino/sources/shopify.py`): a lista `/products.json` não diz a moeda. Por isso, no fim de cada recolha, o scraper abre a página de um produto, que diz a moeda (`price_currency`), e confirma que é a do config e que o preço é igual ao da lista. Se não bater certo, essa loja não é gravada nesse dia: dados com a moeda errada são piores do que dados em falta.
- **YoungLA** (`roupadetreino/sources/shopify_pages.py`, `type: shopify_pages`): o `/products.json` responde 429 (Cloudflare), mas o `robots.txt` diz que o HTML dos produtos é rastreável. Por isso, como a MyProtein e a Gymshark, lê o sitemap e abre uma página por produto (cada cor é uma página; as cópias por idioma `/de/...` ficam de fora). As variantes vêm do JSON do tema que a página já traz (`var Variants`: cada tamanho/cor com id, preço, preço riscado e stock) e a moeda vem do JSON-LD. Uma página que responda 404/410 conta como "desaparecida", não como falha; uma página noutra moeda que não a do config não é gravada. (Uma loja Shopify cujas páginas não tragam esse JSON do tema é lida pelas ofertas do JSON-LD, sem preço riscado.)
- **MyProtein** (`roupadetreino/sources/myprotein.py`): lê o sitemap de produtos e fica só com os caminhos de `include_paths` (roupa e acessórios, não suplementos). Cada página traz os dados schema.org (JSON-LD) que as lojas publicam para os motores de busca: cada tamanho com SKU, preço, preço riscado, moeda e stock. Cada cor é uma página própria. Uma página que falhe é saltada. Se falharem mais de 5% (mínimo 10), nada é gravado nesse dia, para não marcar como inativos produtos que só não foram lidos.
- **GASP** (`roupadetreino/sources/gasp.py` + `roupadetreino/browser.py`): o HTML que o servidor envia traz o nome e as imagens, mas **não os tamanhos nem o stock**. Esses só aparecem depois de o JavaScript da página pedir à API da Centra (`.../checkout-api.../products/<id>`). Por isso cada página de produto (do `sitemap.xml`) é aberta num Chromium sem janela, e lê-se a resposta dessa API. O ID do produto nos dados da própria página (`__NEXT_DATA__`) diz qual resposta lhe pertence. O browser segue as mesmas regras do cliente HTTP, através dele: mesmo user-agent, `robots.txt` (também para o que a página carrega), pausa entre páginas e paragem em 401/403/429. A página só pode falar com a loja e com `api_host`. Imagens, tipos de letra, CSS e rastreadores nunca são descarregados. Páginas que já não existem (404) são saltadas sem contar como falha. A loja escolhe o mercado pelo IP: a partir de Portugal os preços vêm em EUR; noutra moeda nada é gravado. Um produto que a loja não vende neste mercado — a API responde 404, ou responde sem preço — conta como "não à venda", não como falha (e não espera o tempo todo pelo 404). Se mais de 20% das páginas acabarem assim, é sinal de que o site mudou: erro e nada gravado. No fim, o log diz quantos produtos, quantos não à venda e quantas falhas reais.
- **Sexo por loja** (`gender_by_category` no `config.yaml`): para lojas que só vendem para um sexo. A GASP faz quase só roupa de homem, por isso a categoria `Apparel` fica `men` e os acessórios ficam unissexo, a não ser que o nome diga outra coisa (ex. "Strappy Bra" fica `women`: "bra" conta como sinal de mulher).
- **Sem duplicados** (`roupadetreino/db.py`): o produto é identificado por `(loja, ID da loja)`. Um produto que reaparece atualiza a sua linha. Há no máximo uma observação por variante por dia. Produtos que desaparecem ficam `is_active = 0`, nunca são apagados.
- **Âncora** (`roupadetreino/anchor.py`): faz o mesmo que `ots stamp`. Calcula o SHA-256 do ficheiro `.seal` e junta-lhe um nonce aleatório. Envia **só esse hash** (nunca os dados) aos 4 calendários públicos OpenTimestamps, precisa de pelo menos 2 respostas e grava a prova `.seal.ots`. A prova fica "pendente" até o hash entrar num bloco Bitcoin, umas horas depois.
- **Selos** (`roupadetreino/seal.py`): os dados do dia são serializados de forma canónica (mesmos dados → mesmos bytes) e o hash inclui o hash do selo anterior. Repetir um dia já selado cria uma nova versão, só se os dados mudaram, e nunca reescreve a anterior. `verify` deteta snapshots alterados, cadeia quebrada, preços alterados na base de dados, dias com preços mas sem selo, e provas `.ots` que não pertencem ao seu selo.
- **Backups** (`roupadetreino/backup.py`): cópia consistente com a API de backup do SQLite, depois X25519 + HKDF-SHA256 + AES-256-GCM (biblioteca `cryptography`). Os ficheiros de snapshot e selo são copiados junto, sem encriptação, porque contêm só preços públicos.

## Testes

```powershell
.venv\Scripts\python -m pytest
```

Os testes usam dados de exemplo inventados e nunca fazem pedidos aos sites reais. Também não abrem nenhum browser: o Playwright só é preciso para a recolha da GASP.
