# Первинне налаштування MikroTik у Windows

`mikrotik_provision.py` налаштовує один роутер із RouterOS 7.17 або новішою через SSH і SFTP. Скрипт змінює пароль `admin`, перевіряє режим `advanced` після перезавантаження, скидає конфігурацію зі збереженням користувачів, застосовує файл `.rsc` і перевіряє запуск двох скриптів. Прогрес записується у консоль і локальний журнал.

[Завантажте `Start-MikroTik.exe` для Windows x64](https://github.com/daleka/mikrotik-provisioning/releases/download/v1.1.0/Start-MikroTik.exe). Програма запускається подвійним кліком без встановлення Python.

## Підготовка

- Підключіть ПК напряму до LAN-порту одного роутера. ПК має бачити початкову IP-адресу роутера та адресу після імпорту. Для багатьох заводських конфігурацій початкова адреса — `192.168.88.1` на LAN-порту, зазвичай `ether2` або наступному. Якщо `.rsc` не запускає DHCP, задайте на Windows статичну адресу в потрібній підмережі. [Перший запуск RouterOS](https://manual.mikrotik.com/docs/getting-started/first-time-configuration/)
- Підготуйте `.rsc` у UTF-8 для тієї самої моделі та версії RouterOS. Файл має налаштувати IP-адресу, дозволити SSH з ПК, зберегти вхід як `admin` з новим паролем і запускати потрібні скрипти напряму або за розкладом. Збережіть журналювання `script,info` в пам’ять, щоб програма могла прочитати мітку імпорту. [Імпорт і скидання RouterOS](https://manual.mikrotik.com/docs/getting-started/configuration-management/), [Журнал RouterOS](https://manual.mikrotik.com/docs/diagnostics-monitoring-and-troubleshooting/log/)

## Запуск подвійним кліком

1. Покладіть `router.rsc` у ту саму папку, де лежить `Start-MikroTik.exe`.
2. Двічі клацніть `Start-MikroTik.exe`.
3. Введіть заводський пароль з етикетки або натисніть Enter, якщо заводський пароль порожній. Програма запитує його один раз.

Програма використовує типові параметри або читає `settings.json`, якщо він лежить поруч. Вона встановлює `admin` / `admin`. Для `home → advanced` підтвердьте зміну на роутері, коли програма покаже відповідну вказівку.

Журнал `mikrotik-provision.log` з’явиться поруч зі скриптом. Після завершення вікно ще 12 секунд показує результат і закривається автоматично.

### Параметри для іншого імені файлу або мережі

Якщо потрібні інші параметри, покладіть [settings.json](settings.json) поруч із програмою та відредагуйте його в Блокноті. У полі `config` указуйте лише ім’я файлу `.rsc` у корені папки програми.

| Поле | Типове значення і призначення |
| --- | --- |
| `config` | Ім’я файлу в корені папки програми. Типово `router.rsc`. |
| `host`, `port` | `192.168.88.1` і `22` для початкового входу через SSH. |
| `after_host`, `after_port` | `null` залишає початкову адресу і порт. Задайте нові значення, якщо їх змінює `.rsc`. |
| `scripts` | `[]` вибирає скрипти автоматично, якщо після імпорту в `System > Scripts` їх рівно два. Якщо їх більше, вкажіть масив із двома точними іменами. |
| `log` | `mikrotik-provision.log` поруч із `settings.json`. |

## Запуск із вихідних файлів

Також доступний [готовий ZIP із вбудованим Python](https://github.com/daleka/mikrotik-provisioning/releases/download/v1.0.0/MikroTik-Provisioning-Windows-x64.zip). Розпакуйте його повністю та клацніть `Start-MikroTik.cmd` у розпакованій папці.

Для вихідних файлів із GitHub установіть Python 3. Під час першого запуску через `Start-MikroTik.cmd` бібліотеки встановлюються автоматично. Перед запуском із PowerShell встановіть їх вручну.

```powershell
py -m pip install -r requirements.txt
```

На старих пристроях заводський пароль `admin` може бути порожнім. Якщо пароль вказано на етикетці, перед запуском введіть його в поточному сеансі PowerShell. [Заводські паролі MikroTik](https://manual.mikrotik.com/docs/getting-started/configuration-management/default-configuration-passwords/)

```powershell
$env:MIKROTIK_INITIAL_PASSWORD = [System.Net.NetworkCredential]::new('', (Read-Host 'Початковий пароль' -AsSecureString)).Password
```

Новий пароль за замовчуванням — `admin`. Для пристрою, що піде в робочу мережу, задайте окремий пароль через `MIKROTIK_NEW_PASSWORD`.

```powershell
$env:MIKROTIK_NEW_PASSWORD = [System.Net.NetworkCredential]::new('', (Read-Host 'Новий пароль' -AsSecureString)).Password
```

Передайте повний шлях до `.rsc` і точні імена двох скриптів у `System > Scripts`.

```powershell
py .\mikrotik_provision.py --config "C:\MikroTik\router.rsc" --scripts "script-one" "script-two"
```

| Параметр | Призначення |
| --- | --- |
| `--host`, `--port` | Початкова адреса та порт SSH. Типово `192.168.88.1` і `22`. |
| `--after-host`, `--after-port` | Адреса та порт SSH після застосування `.rsc`. Вкажіть, якщо вони змінюються. |
| `--log` | Шлях до журналу. Типово `mikrotik-provision.log` у поточному каталозі. |
| `--script-check started`, `--script-check running` | `started` перевіряє факт запуску кожного скрипта, `running` перевіряє наявність обох у списку активних задач. Типово `started`. |
| `--script-wait` | Час очікування перевірки скриптів у секундах. Типово `120`. |
| `--boot-wait`, `--startup-delay` | Час очікування SSH після перезавантаження і затримка перед імпортом у RouterOS. Типово `240` і `10` секунд. |
| `--initial-host-key`, `--after-host-key` | Очікувані відбитки SSH-ключів у форматі `SHA256:…`. |

Скидання може згенерувати новий SSH-ключ роутера. На ізольованому прямому з’єднанні скрипт за замовчуванням приймає ключ на першому вході та після скидання. В обох випадках можна задати відомий відбиток явно. Після скидання скрипт підтверджує імпорт за унікальною міткою в журналі роутера. [SSH у RouterOS](https://manual.mikrotik.com/docs/management-tools/ssh/)

## Що відбувається після запуску

1. Якщо активний режим `home`, скрипт запитує `advanced` і чекає підтвердження кнопкою на роутері або вимкненням і ввімкненням живлення. Підтвердження запускає перезавантаження. Якщо `advanced` уже активний, скрипт перезавантажує роутер через SSH. Після повернення SSH він перевіряє режим. [Режими RouterOS](https://manual.mikrotik.com/docs/system-information-and-utilities/device-mode/)
2. Скрипт завантажує `.rsc` до скидання, щоб файл був доступний після втрати початкової IP-конфігурації. RouterOS скидає конфігурацію з `keep-users=yes` і `no-defaults=yes`, а після запуску застосовує `.rsc` через `run-after-reset`. На імпорт із затримкою відведено до двох хвилин. [Команда скидання RouterOS](https://manual.mikrotik.com/docs/cli-reference/system/reset-configuration/)
3. Скрипт підключається за адресою, заданою для стану після імпорту, і перевіряє два вибрані скрипти. `started` читає лічильник запусків і враховує мітку, якщо запуск уже був зафіксований під час імпорту. Для перевірки успішного завершення потрібна ознака результату від самого скрипта. [Скрипти RouterOS](https://manual.mikrotik.com/docs/cli-reference/system/script/), [Активні задачі](https://manual.mikrotik.com/docs/cli-reference/system/script/job/)

Для повторюваного першого запуску партії заводських RouterBOARD з RouterOS 7.22 або новішою MikroTik підтримує FlashFig під Windows. `Mode script` встановлює `advanced`, а `Config script` застосовує `.rsc`. FlashFig приймає конфігураційний файл розміром до 4 000 байтів і зберігає його як користувацьку конфігурацію за замовчуванням. Запуск двох скриптів перевіряється після завантаження пристрою. [FlashFig](https://manual.mikrotik.com/docs/management-tools/flashfig/)

Повний цикл потребує перевірки на цільовій моделі RouterBOARD з вашим `.rsc` та обома скриптами.
