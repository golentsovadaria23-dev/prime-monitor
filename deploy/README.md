# Расписание и сервер

Здесь всё, что нужно, чтобы `prime report --next` запускался сам: на ноутбуке
(раздел 3.9 задания) и на домашнем сервере, который работает круглосуточно
(раздел 9).

| Файл | Что делает |
|---|---|
| `run.sh` | один запуск по расписанию: `prime report --next`, запись в `logs/cron.log`, сообщение в Telegram при сбое |
| `notify_failure.py` | короткое сообщение «запуск за такую-то дату упал: тип ошибки», без паролей и токенов |
| `show_runs.py` | журнал автоматических запусков за 7 и более дней, для защиты |
| `macos/install.sh` | расписание на macOS через launchd |
| `linux/install_cron.sh` | расписание на Linux через cron |
| `linux/install_bot_service.sh` | `prime bot` службой systemd: работает постоянно, сам поднимается после перезагрузки и сбоя |
| `windows/register-vm-autostart.ps1` | автозапуск виртуальной машины при включении Windows и отключение сна |

## Как это работает

Каждый запуск обрабатывает **один** день: первую дату из периода
`[period] start ... end` в `config.toml`, которой ещё нет в таблице
`processed_days`. Отсюда два свойства, которые требует задание:

* **Сбой посреди дня.** Результаты дня и отметка «день обработан» пишутся
  одной транзакцией. Если запуск упал, отметки нет, и следующий запуск
  обработает этот же день заново, без частично записанных данных.
* **Компьютер был выключен.** Пропущенные запуски ничего не ломают:
  следующий запуск начнёт с первого необработанного дня, а не с «сегодняшнего».

Когда период кончился (последняя дата отчёта 31.08.2026), запуск пишет в журнал,
что обрабатывать нечего, и выходит с кодом 0, без тревоги.

Журналов три, и все они в `logs/` (в Git не попадают):

* `logs/cron.log` пишет `run.sh`: строки `START`, `OK`, `FAIL code=…`, `SKIP`;
  по нему видно, что расписание срабатывало, даже когда обрабатывать было нечего;
* `logs/prime.log` пишет сама система: за какую дату, сколько данных, какие
  проверки, что отправлено;
* таблица `runs` в `data/prime.db`: каждый запуск по дате, его итог и ошибка.

```bash
uv run python deploy/show_runs.py            # всё это за последние 7 дней
uv run python deploy/show_runs.py --days 14
```

### Сообщение о сбое

Если `prime report --next` вернул ненулевой код, `run.sh` вызывает
`notify_failure.py`. Он берёт дату и тип ошибки из `runs` и отправляет в Telegram:

```text
❌ ПРАЙМ: запуск за 2026-08-17 упал
Сервер: prime-server, код выхода 1
Ошибка: OperationalError: connection timeout
Следующий запуск начнёт с этого же дня.
```

Токен берётся из `TELEGRAM_BOT_TOKEN` в `.env`. Чат: `TELEGRAM_ALERT_CHAT_ID`
из `.env`, если хотите получать сбои лично себе, иначе `[telegram] chat_id`
из `config.toml`. Проверить текст, ничего не отправляя:

```bash
uv run --no-project python deploy/notify_failure.py --code 1 --since 2000-01-01 --dry-run
```

---

## 1. Расписание на ноутбуке (macOS)

**Почему не из папки на Рабочем столе.** macOS закрывает «Рабочий стол»,
«Документы» и «Загрузки» от фоновых задач: launchd и cron получат
`Operation not permitted`. Переносить рабочую папку не нужно. Для расписания
делаем отдельный клон в `~/work`, у него своя база `data/prime.db` и свои журналы:

```bash
mkdir -p ~/work && cd ~/work
git clone https://github.com/golentsovadaria23-dev/prime-monitor.git
cd prime-monitor
uv sync
cp ~/Desktop/Учёба/"Програмирование на Python для бизнес-аналитики"/prime-monitor/.env .env
chmod 600 .env
```

Сначала один ручной запуск, расписание только после него (если в `.env`
опечатка, частые запуски заблокируют вход в учебную базу):

```bash
uv run prime report --date 2026-06-10 --out stdout
```

Потом расписание:

```bash
deploy/macos/install.sh                 # каждый день в 09:00
deploy/macos/install.sh --every-minute  # раз в минуту: неделя истории за 7 минут
deploy/macos/install.sh --remove        # снять
```

Скрипт сам находит полный путь к `uv` (у launchd свой короткий `PATH`) и
кладёт задание в `~/Library/LaunchAgents/ru.hse.prime-monitor.plist`.
Если ноутбук спал в 09:00, launchd выполнит пропущенный запуск при пробуждении.
Если был выключен, запуск пропадёт, а следующий продолжит с первого
необработанного дня.

Проверить оба сценария из 3.9:

```bash
launchctl kickstart gui/$(id -u)/ru.hse.prime-monitor   # запуск прямо сейчас
tail -n 20 logs/cron.log
uv run python deploy/show_runs.py --days 1
```

* *Сбой посреди дня:* временно испортите `PRIME_DSN` в `.env`, запустите,
  убедитесь, что в `runs` есть `failed` и пришло сообщение о сбое; верните
  `.env`, запустите снова: обработан тот же день.
* *Пропуск запусков:* снимите расписание на пару минут (`--remove`), поставьте
  `--every-minute` снова: даты в `runs` идут подряд, без дыр.

Обновить копию: `cd ~/work/prime-monitor && git pull && uv sync`.

---

## 2. Сервер: Ubuntu Server в VirtualBox на домашнем Windows-компьютере

Схема: Windows-компьютер дома не выключается, в VirtualBox на нём работает
Ubuntu Server без окна, в Ubuntu cron раз в сутки запускает `run.sh`.
Python-процесс не висит постоянно: запуск отрабатывает и завершается.

Сервер должен работать **не позже 19 декабря**, чтобы к защите 26 декабря был
журнал за 7 дней.

### 2.1. Windows: VirtualBox и виртуальная машина

1. Скачайте VirtualBox для Windows с https://www.virtualbox.org/wiki/Downloads
   и установите. Если установщик попросит Microsoft Visual C++ Redistributable,
   поставьте его по ссылке из сообщения.
2. Скачайте образ **Ubuntu Server LTS** (`.iso`) с https://ubuntu.com/download/server
   (у нас стоит 26.04.1 LTS).
3. VirtualBox → «Создать»:
   * имя `Prime_Monitor_Server` (его же передаём скрипту автозапуска в 2.7);
   * образ: скачанный `.iso`, галочку «Пропустить автоматическую установку» **поставить**;
   * память 2048 МБ, 2 процессора, диск 20 ГБ.
4. Настройки машины → «Сеть» → Адаптер 1: «NAT» → «Дополнительно» →
   «Проброс портов» → добавить правило: протокол TCP, порт хоста `2222`,
   порт гостя `22`. Так к серверу можно зайти по SSH.
5. Запустите машину и установите Ubuntu:
   * язык English (так проще читать ошибки);
   * сеть и прокси оставить как есть;
   * диск: «Use an entire disk»;
   * пользователь `prime_admin`: от него и работает проект (cron, бот, `.env`);
   * **Install OpenSSH server: отметить**;
   * дополнительные snap-пакеты не нужны.
   В конце установщик попросит вынуть установочный диск: нажмите Enter
   (VirtualBox отключает `.iso` сам). Если после перезагрузки снова открылся
   установщик: выключите машину, «Настроить» → «Носители», удалите диск с `.iso`.

### 2.2. Вход по SSH-ключу с Windows

Работаем с того же Windows-компьютера через проброшенный порт. Вход по ключу,
без пароля: так команды можно запускать из скриптов, а пароль никуда не пишется.

Ключ лежит в `C:\keys`, а не в `%USERPROFILE%\.ssh`: в имени пользователя
Windows кириллица, и OpenSSH с таким путём работает ненадёжно.

PowerShell на Windows:

```powershell
# один раз: ключ без пароля для сервера
ssh-keygen -t ed25519 -N '""' -C prime-server-admin -f C:\keys\prime_server

# положить открытый ключ на сервер; спросит yes и пароль prime_admin
Get-Content C:\keys\prime_server.pub | ssh -o UserKnownHostsFile=C:\keys\known_hosts -p 2222 prime_admin@127.0.0.1 "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"

# дальше вход без пароля
ssh -i C:\keys\prime_server -o IdentitiesOnly=yes -o UserKnownHostsFile=C:\keys\known_hosts -p 2222 prime_admin@127.0.0.1
```

С другого компьютера в домашней сети вместо `127.0.0.1` укажите IPv4-адрес
Windows-компьютера (`ipconfig`). Если Windows спросит про брандмауэр для
VirtualBox, разрешите доступ в частной сети.

### 2.3. Ubuntu: система

Команды с `sudo` спрашивают пароль `prime_admin`, поэтому их запускаем с `-t`
(одна команда, пароль один раз):

```powershell
ssh -t -i C:\keys\prime_server -p 2222 prime_admin@127.0.0.1 "sudo apt update && sudo apt -y upgrade && sudo apt -y install sqlite3 && sudo timedatectl set-timezone Europe/Moscow && sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target && sudo lvextend -r -l +100%FREE /dev/ubuntu-vg/ubuntu-lv && df -h /"
```

* `Europe/Moscow`: время в crontab будет московским;
* `mask sleep...`: виртуальная машина не засыпает;
* `lvextend`: установщик Ubuntu отдаёт системе только половину диска
  (10 из 20 ГБ), команда расширяет её на весь диск.

`git`, `curl` и `tmux` в Ubuntu Server уже есть. Автоматические обновления
безопасности включены, перезагрузки после них переживут cron и бот (см. 2.6).

### 2.4. Ubuntu: проект

От `prime_admin`, без sudo:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env
git clone https://github.com/golentsovadaria23-dev/prime-monitor.git
cd prime-monitor
uv sync --frozen
uv run prime --help          # проверка, что всё встало
```

Секреты. `.env` создаётся прямо на сервере и закрывается от других
пользователей. В Git, в журнал и в сторонние сервисы он не попадает:

```bash
cp .env.example .env
chmod 600 .env
ls -l .env       # должно быть -rw------- prime_admin prime_admin
```

Значения вписывает владелец ключей сам, с Windows:

```powershell
ssh -t -i C:\keys\prime_server -p 2222 prime_admin@127.0.0.1 "nano ~/prime-monitor/.env"
```

* `PRIME_DSN` и блок `CH_*`: из ответа бота курса на `/db`;
* `TELEGRAM_BOT_TOKEN`: от @BotFather;
* `LLM_BASE_URL` и `LLM_MODEL`: локальная модель для агента в боте (2.6б);
* `TELEGRAM_CHAT_IDS`: можно оставить пустым, бот пришлёт chat_id, когда его
  добавят в чат (2.6а).

Сохранить в nano: Ctrl+O, Enter; выйти: Ctrl+X.

Другой способ, если в окне VirtualBox или nano не работает буфер обмена:
заполнить `.env` на Windows в Блокноте и скопировать на сервер по SSH.

```powershell
notepad "C:\Users\Юлианна\Desktop\Matvey\prime-monitor\.env"
scp -i C:\keys\prime_server -P 2222 "C:\Users\Юлианна\Desktop\Matvey\prime-monitor\.env" prime_admin@127.0.0.1:prime-monitor/.env
ssh -i C:\keys\prime_server -p 2222 prime_admin@127.0.0.1 "sed -i 's/\r$//' ~/prime-monitor/.env; chmod 600 ~/prime-monitor/.env"
```

* у `scp` порт задаётся заглавной `-P`, у `ssh` строчной `-p`;
* `sed` убирает виндовые концы строк (`\r`): иначе невидимый символ попадёт
  в конец каждого значения и, например, пароль к базе не подойдёт;
* `chmod 600`: файл читает только `prime_admin`.

`prime report` читает `.env` при каждом запуске. Бот перечитывает на лету
только `TELEGRAM_CHAT_IDS`; после правки токена или `LLM_*` его нужно
перезапустить (`sudo systemctl restart prime-bot`).

Ручная проверка до расписания, с выводом в консоль:

```bash
uv run prime report --date 2026-06-10 --out stdout --no-send
```

Если подключение не прошло, исправьте `.env` и повторите. Расписание ставим
только после успешного ручного запуска.

### 2.4а. Чат для сводок и пробная отправка

Сводки и алёрты уходят в чаты из `TELEGRAM_CHAT_IDS`. Узнать chat_id
помогает сам бот: он присылает его, когда его добавляют в чат.

1. Запустите бота вручную (до службы systemd из 2.6а он ещё не работает):
   ```bash
   cd ~/prime-monitor
   nohup uv run --frozen prime bot > logs/bot-manual.log 2>&1 &
   tail logs/bot-manual.log          # «Бот @... слушает Telegram»
   ```
2. В @BotFather: `/setprivacy` → бот → `Disable`. Иначе в группах до бота
   не доходят простые упоминания (`@имя_бота вопрос`), только команды и ответы
   на его сообщения. Если бот уже был в группе, удалите его и добавьте заново.
3. Добавьте бота в группу или напишите ему `/start` в личку. Он расскажет
   о себе и пришлёт chat_id этого чата со строкой для `.env`. В любой момент
   chat_id можно спросить командой `/chatid`.
4. Впишите chat_id в `.env`: `TELEGRAM_CHAT_IDS=-1001234567890`, несколько
   чатов через запятую. chat_id не секрет. Перезапуск не нужен: бот и
   `prime report` перечитывают список сами.
5. Пробная отправка в Telegram за уже посчитанный день:
   ```bash
   uv run --frozen prime report --date 2026-06-10
   ```
   Сводка должна прийти во все чаты из списка.
6. Остановите ручной запуск, дальше бот работает службой (2.6а):
   ```bash
   pkill -f "prime bot"
   ```

### 2.5. Стартовая дата: чтобы история не кончилась до защиты

Сервер обрабатывает один день в сутки, а последняя дата отчёта 31.08.2026.
Если просто начать с `start` из `config.toml` (01.02.2026), история не кончится,
но в неделю защиты сервер будет обрабатывать обычные февральские дни.

Предлагаем выровнять так, чтобы утром 26 декабря сервер сам обработал отчёт
за **24.08.2026** (массовые отмены 23 августа), а история закончилась 2 января.
Для этого перед включением cron досчитываем историю пакетом, без отправки:

| Первый автозапуск утром | Команда досчёта накануне |
|---|---|
| 17 декабря | `uv run prime report --start 2026-02-01 --end 2026-08-14 --no-send` |
| 18 декабря | `uv run prime report --start 2026-02-01 --end 2026-08-15 --no-send` |
| 19 декабря | `uv run prime report --start 2026-02-01 --end 2026-08-16 --no-send` |

Правило: конец досчёта = 24.08.2026 − (26 − день первого автозапуска) − 1.
Досчёт с 01.02 нужен ещё и для норм алёртов: правило по отменам берёт
4 предыдущие недели из уже сохранённых результатов. Досчёт идёт долго
(около 200 дней), запускайте его в `tmux` или просто не закрывайте SSH.

Если сервер в какие-то сутки не работал, он отстанет на день, но не перескочит:
утром 26 декабря будет отчёт за дату чуть раньше 24.08.

### 2.6. Ubuntu: расписание и проверка перезагрузки

```bash
cd ~/prime-monitor
deploy/linux/install_cron.sh            # каждый день в 06:15 по Москве
crontab -l                              # строка с меткой # prime-monitor
```

Проверить, что запуск по расписанию действительно состоялся: можно на
один раз поставить время через пару минут (`deploy/linux/install_cron.sh --at 21:47`),
дождаться строки `OK` в `logs/cron.log` и вернуть 06:15.

Перезагрузка без ручных действий:

```bash
sudo reboot          # спросит пароль prime_admin
```

После перезагрузки cron стартует сам (служба включена в Ubuntu по умолчанию).
На следующее утро в `logs/cron.log` должна появиться новая пара `START` / `OK`.

### 2.6а. Ubuntu: бот работает постоянно

`prime report --next` запускается раз в сутки и завершается, а бот
(`prime bot`: приветствие с chat_id в новых чатах, ответы агента на
упоминания) должен слушать Telegram всё время. Его ставим службой systemd,
один раз, через `ssh -t` (sudo спросит пароль):

```bash
sudo ~/prime-monitor/deploy/linux/install_bot_service.sh /home/prime_admin/prime-monitor prime_admin
systemctl status prime-bot       # active (running)
journalctl -u prime-bot -f       # «Бот @... слушает Telegram»
```

Новый чат подключается так же, как в 2.4а (шаги 2-4), уже без ручного запуска.
Проверка агента: `@имя_бота какие инциденты сейчас открыты?` (нужна модель, 2.6б).

После `git pull` бота нужно перезапустить: `sudo systemctl restart prime-bot`.

### 2.6б. Windows: локальная модель для агента

Агент в боте работает на локальной модели, данные никуда наружу не уходят.
Модель запускаем на Windows-хосте: у виртуальной машины всего 2 ГБ памяти.
Бот обращается к ней через OpenAI-совместимый API, поэтому подойдёт Ollama,
llama.cpp (`llama-server`) или LM Studio. Ниже вариант с Ollama.

1. Поставьте Ollama для Windows: https://ollama.com/download
2. Скачайте модель с поддержкой вызова инструментов (tool calling), PowerShell:
   ```powershell
   ollama pull qwen3:8b
   ollama run qwen3:8b "Привет"     # проверка, что модель отвечает
   ```
3. В `.env` на сервере:
   ```text
   LLM_BASE_URL=http://10.0.2.2:11434/v1
   LLM_MODEL=qwen3:8b
   ```
   `10.0.2.2` это адрес Windows-хоста изнутри ВМ с сетью NAT. VirtualBox
   переводит его в `127.0.0.1` хоста, поэтому Ollama не нужно открывать в сеть
   и трогать брандмауэр.
4. Проверка из ВМ:
   ```bash
   curl -s http://10.0.2.2:11434/v1/models
   ```

**Какую модель можно взять.** Любую, Ollama и `qwen3:8b` здесь только пример.
Модель меняется строкой `LLM_MODEL`, сервер строкой `LLM_BASE_URL`, код
трогать не нужно. Два условия:

* сервер отдаёт OpenAI-совместимый API (`POST {LLM_BASE_URL}/chat/completions`):
  Ollama, llama.cpp (`llama-server`), LM Studio, vLLM и другие. Он может
  работать где угодно, откуда до него достаёт ВМ: на этом Windows-компьютере,
  на другом компьютере в домашней сети или на VPS. Если сервер требует ключ,
  впишите его в `LLM_API_KEY`;
* модель умеет вызывать инструменты (tool calling): цифры агент получает
  только SQL-запросами к базе. В Ollama такие модели помечены тегом `tools`
  (например, qwen3, llama3.1, mistral). Модель без этого ответит, но цифры
  достать не сможет.

Модели до 7-8B параметров хуже пишут SQL: на быстрые вопросы их хватает,
на сложных они могут ошибаться.

Приложение Ollama стартует при входе в Windows. Если компьютер перезагрузился
и в систему никто не вошёл, модель не работает: бот при этом отвечает, что
агент недоступен, а сводки идут как обычно.

### 2.7. Windows: машина стартует сама, компьютер не засыпает

PowerShell **от имени администратора**, в папке с репозиторием на Windows
(или скачайте один файл `deploy/windows/register-vm-autostart.ps1`):

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\windows\register-vm-autostart.ps1 -VmName Prime_Monitor_Server
```

Скрипт:

* создаёт задачу Планировщика «PRIME VM autostart»: при включении Windows,
  ещё до входа в систему, через минуту выполняется
  `VBoxManage startvm Prime_Monitor_Server --type headless`;
* отключает сон и гибернацию от сети (`powercfg`), иначе машина замрёт вместе с компьютером.

Windows спросит пароль вашей учётной записи: он нужен Планировщику, чтобы
запускать задачу без входа. Если входите по PIN, введите именно пароль
от учётной записи (Microsoft или локальной).

Проверка: перезагрузите Windows, **не входите в систему**, подождите 3 минуты
и зайдите с другого компьютера в сети `ssh -p 2222 prime_admin@<IPv4 Windows>`. Если пускает, всё работает.
Если нет: войдите в Windows, «Планировщик заданий» → «PRIME VM autostart» →
вкладка «Журнал», и `"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe" list runningvms`.

Ещё два момента на Windows:

* «Параметры» → «Центр обновления Windows» → «Период активности»: поставьте
  на время, когда идёт запуск (06:00-07:00), чтобы обновление не перезагружало
  компьютер прямо в этот момент. Перезагрузки в другое время безопасны.
* Перед выключением Windows лучше аккуратно погасить машину:
  `VBoxManage controlvm Prime_Monitor_Server acpipowerbutton`. Если Windows выключится
  сама, данные не пострадают: SQLite пишет день одной транзакцией.

### 2.8. Обновление до новой версии

На сервере, от `prime_admin`:

```bash
cd ~/prime-monitor
git pull
uv sync
uv run prime report --date 2026-06-10 --out stdout --no-send   # быстрая проверка
sudo systemctl restart prime-bot   # бот подхватит новую версию
```

`.env`, `data/prime.db` и `logs/` в Git не входят, `git pull` их не трогает:
обработанные дни и журнал запусков сохраняются. Если в новой версии поменялся
`config.toml`, он придёт вместе с `git pull`. Если поменялся `.env.example`,
сравните его с `.env` и допишите новые переменные руками.

Если новая версия меняет формулы и старые результаты надо пересчитать:

```bash
uv run prime report --start 2026-02-01 --end <последний обработанный день> --no-send
```

### 2.9. Что показать на защите

```bash
ssh -i C:\keys\prime_server -p 2222 prime_admin@127.0.0.1
cd ~/prime-monitor
crontab -l                                # расписание
cat deploy/run.sh                         # как устроен запуск
ls -l .env                                # -rw------- , содержимое не показываем
uv run python deploy/show_runs.py         # журнал запусков за 7 дней
tail -n 50 logs/prime.log                 # что делал последний запуск
```

И сообщения в Telegram, которые сервер прислал сам за эту неделю.
