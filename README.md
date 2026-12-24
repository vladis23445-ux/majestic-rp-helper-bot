# Majestic RP — бот по законодательной базе (Orlando)

Локальный Discord-бот, который отвечает на вопросы по Уголовному, Административному, Дорожному и Процессуальному кодексам штата San-Andreas сервера **Majestic RP | Orlando**.

## Что внутри

- `bot.py` — слэш-команды (`/ask`, `/rules_add`, `/rules_import`, `/rules_delete`, `/rules_list`, `/rules_stats`)
- `search.py` — BM25-поиск (заголовки в 3 раза весомее текста, русский стемминг)
- `store.py` — хранилище правил `data/rules.jsonl`
- `prepare_corpus.py` — нарезка выгруженных с форума кодексов на статьи
- `corpus/orlando-uk.jsonl`, `orlando-ak.jsonl`, `orlando-dk.jsonl`, `orlando-pk.jsonl` — статьи четырёх кодексов (415 записей)

## Наполнение базы

База уже заполнена из разделов форума «Законодательная база» (Majestic RP | Orlando):

| Кодекс | Статей | Источник |
|---|---|---|
| Уголовный (УК) | 149 | https://forum.majestic-rp.ru/threads/ugolovnyi-kodeks-shtata-san-andreas.3232577/ |
| Административный (АК) | 86 | https://forum.majestic-rp.ru/threads/administrativnyi-kodeks-shtata-san-andreas.3232568/ |
| Дорожный (ДК) | 74 | https://forum.majestic-rp.ru/threads/dorozhnyi-kodeks-shtata-san-andreas.3232575/ |
| Процессуальный (ПК) | 106 | https://forum.majestic-rp.ru/threads/protsessual-nyi-kodeks-shtata-san-andreas.3232571/ |

## Установка и запуск

1. Токен — в `.env` (создан).
2. Запуск: `.venv\Scripts\python.exe bot.py`
3. Обновить базу из `corpus/orlando-*.jsonl`:
   ```
   .venv\Scripts\python.exe -c "import importlib, store; r=store.load_rules(); by={x.id:x for x in r}; [r.append(store.Rule(id=d['id'],title=d['title'],url=d['url'],text=d['text'])) for f in __import__('glob').glob('corpus/orlando-*.jsonl') for d in map(__import__('json').loads,[l for l in open(f,encoding='utf-8') if l.strip()]) if d['id'] not in by]; store.save_rules(r)"
   ```
4. Перечитать данные: команда бота перезапускается (`bot.py`), т.к. база загружается при старте.

## Упоминание в чате

Напишите в канале сообщение с упоминанием бота и вопросом:

```
@Majestic RP Helper что делать, если меня оскорбили при исполнении?
```

Бот создаст ветку с вопросом в названии и ответит в ней. Дальше в этой ветке можно задавать следующие вопросы без упоминания — бот ответит туда же. Для работы включено право `MESSAGE CONTENT INTENT` в портале разработчика.

## Установка на другой сервер (`/setup`)

Команда `/setup` работает в любом чате (на сервере, в личке, в группе) — у неё включены user install и все контексты, поэтому её можно вызвать, даже если бота нет на сервере. Бот публично отвечает с двумя кнопками:

- **«Установить себе (любой чат)»** — user install: `https://discord.com/oauth2/authorize?client_id=1585372989392822417&integration_type=1&scope=applications.commands`. Бот добавляется в приложения аккаунта, после этого `/ask` работает в любом чате и в ЛС без прав администратора.
- **«Добавить на сервер»** — guild install: `https://discord.com/oauth2/authorize?client_id=1585372989392822417&permissions=326417599488&scope=bot+applications.commands`. Нужно право «Управлять сервером»; после добавления команды синхронизируются (`on_guild_join`), бот отвечает на упоминания и создаёт ветки.

В портале разработчика включены оба контекста установки (пользователями и гильдиями). Команды `/setup` и `/ask` помечены `allowed_installs(guilds=True, users=True)` и `allowed_contexts(guilds=True, dms=True, private_channels=True)`, глобальная синхронизация выполняется в `on_ready`.

Прямая ссылка:
https://discord.com/oauth2/authorize?client_id=1585372989392822417&permissions=326417599488&scope=bot+applications.commands

## Как обновлять статьи

- Перевыгрузить кодекс с форума можно через встроенный браузер (JS-защита форума проходится обычным браузером), сохранить JSON вида `[{"name": "...", "url": "...", "text": "..."}]` в `corpus/orlando-codes.json`, затем `python prepare_corpus.py` и импорт.
- Вручную: `/rules_add` или `/rules_import` (админам сервера).
