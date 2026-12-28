# Тяжёлые прогоны на другой машине (`remote-run`): план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Второй одновременный тяжёлый прогон Gradle или Cargo уходит с рабочей станции на другую машину целиком, а агент получает тот же вывод, код завершения и отчёты.

**Architecture:** Команда `bin/remote-run` решает, где выполнять сборку. Для другой машины она снимает дерево во временный коммит, отправляет его через `git push` по SSH и разговаривает с помощником. Помощник — один файл Python, который приходит туда по тому же соединению и работает главным процессом временной службы systemd. Хук Claude Code подсказывает `remote-run`, когда агент запускает тяжёлую сборку напрямую.

**Tech Stack:** Python без сторонних библиотек (3.11+ здесь, 3.9+ на другой машине), git 2.41+, OpenSSH, systemd, `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-28-remote-run-design.md`, ветка `feat/remote-run`. Где план расходится с дизайном, верен план; расхождения перечислены в следующем разделе.

Для согласования достаточно прочитать до раздела «Файлы». Задачи ниже написаны для исполнителя.

## Что изменилось по сравнению с дизайном

Первые три пункта — результат проверок на временных репозиториях и на командах агентов за прошлую неделю.

1. **Файлы приходят байт в байт.** Снимок из дизайна менял файлы, у которых окончания строк расходятся с `.gitattributes` (`* text=auto`, `*.bat eol=crlf`). Теперь git на обеих сторонах читает атрибуты из пустого дерева (`--attr-source`), поэтому нужен [git 2.41+](https://www.kernel.org/pub/software/scm/git/docs/RelNotes/2.41.0.adoc).
2. **`git reset --mixed` вместо `--soft`.** С `--soft` один новый файл делал версию по тегам `-dirty` там, но не здесь.
3. **Хук терпит рядом другие простые команды**, например `date` или `echo "exit $?"`. Вызов сборки по-прежнему должен быть один. Из команд Gradle за неделю строгая форма дизайна остановила бы 10, такая — 23. Число 40 в дизайне относилось к более мягкому разбору.
4. **Версии сверяются до старта:** cargo и мажорная версия JDK. Иначе чужая версия вернула бы красный результат, не связанный с кодом.
5. **`--offline`, `--frozen` и `--target` остаются здесь** по той же причине: на другой машине может не быть зависимостей или нужной цели.
6. **Раз в 5 минут печатается строка, что прогон жив.** `build-runner` считает зависшим вывод, который не растёт 10 минут, а интеграционные тесты молчат дольше.
7. **Больше 256 МиБ неотслеживаемых файлов** (например, дамп памяти) — прогон остаётся здесь, файл назван.
8. **Секреты не передаются** даже из разрешённых групп переменных: имена с `TOKEN`, `PASSWORD`, `SECRET`, `CREDENTIAL`, `PRIVATE`, `API_KEY`. Исключение — имена, прямо указанные в `pass_env`.
9. **Папка дерева там — обычный репозиторий**, а не worktree от bare: такие worktree понимают не все инструменты.
10. **Сообщения команды, README и протокол — на английском**, как весь плагин. В дизайне примеры были по-русски.

## Global Constraints

- Репозиторий публичный: в коде, тестах, документах и коммитах нет адресов, имён машин и закрытых проектов. В примерах машина — `laptop`, адрес — `laptop.example`.
- Только стандартная библиотека. `remote_run/helper.py` самодостаточен, синтаксис Python 3.9. `tomllib` импортирует только `config.py`.
- Без файла `~/.config/build-forge/remote.toml`, не на Linux и на Python старше 3.11 команда выполняется на месте, а хук молчит.
- Не меняются worktree (кроме каталогов с отчётами), его индекс, ссылки и объекты, `origin` проекта и submodule. На другой машине команда пишет и удаляет только внутри `root`.
- Свои сообщения идут в stderr с префиксом `remote-run: `. Последняя строка прогона — `remote-run: exit N`; у `status` и `hook` её нет.
- Строка `remote-run: running here: ПРИЧИНА` или `remote-run: running on "ИМЯ"` печатается один раз, в момент настоящего старта. По ней `build-runner` узнаёт, где идёт прогон.
- Коды: код самой команды; 128+N после сигнала N; 2 — неверный вызов; 127 — программы нет; 75 — результата нет.
- Времена лежат в `remote_run/timing.py`: `Timing(probe=5, heartbeat=10, silence=60, transfer=300, stop_wait=15, notice=300)`, секунды. Тесты передают свои через `main(argv, timing=…)`.
- Состояние этой стороны: `~/.local/state/build-forge/`, права 0700. Там `slot.lock`, `trees/<дерево>.lock`, `reports/<прогон>/`, `remote-run.jsonl`.
- Тесты: `python3 -m unittest discover -s tests`, без сети и настоящего домашнего каталога, каждый файл быстрее 30 секунд. Файлы независимы, их можно запускать одновременно. Весь набор проходит в конце каждой задачи.
- Версию плагина не поднимать. Коммиты на английском, файлы добавлять явными путями.

## Review Focus

1. На другой машине другой JDK или cargo либо `java` не найдена: прогон там не начинается и уходит дальше с названной причиной, а не возвращает красный результат (Task 7).
2. Отмена застала перенос на середине, остался `index.lock` или полупустая папка: следующий прогон чинит её сам, без `--fresh` (Task 6).
3. Интеграционные тесты молчат 15 минут: вывод всё равно растёт, прогон не объявляют зависшим (Tasks 1 и 7).
4. Окончания строк в файле расходятся с `.gitattributes`: на другой машине те же байты (Task 4).
5. В дереве лежит неотслеживаемый дамп памяти на гигабайты: его не сжимают и не отправляют (Task 4).

## Файлы

- `bin/remote-run` — вызывает `remote_run.cli.main()`.
- `remote_run/cli.py` — аргументы, выбор места, последняя строка; `timing.py` — времена.
- `remote_run/worktree.py` — поиск дерева, вызов git, имена папок.
- `remote_run/commands.py` — какие программы принимаются, какие команды тяжёлые; `config.py` — чтение `remote.toml`.
- `remote_run/here.py` — запуск на месте; `snapshot.py` — снимок и отправка.
- `remote_run/helper.py` — всё, что выполняется на другой машине. Кадры и блокировки эта сторона берёт оттуда же.
- `remote_run/machine.py` — SSH и опрос; `session.py` — один прогон там; `reports.py` — приём отчётов.
- `remote_run/journal.py` — журнал; `hook.py` и `claude-hooks/hooks.json` — хук.
- `skills/build/references/remote.example.toml` — пример конфига из дизайна, комментарии на английском.
- `tests/remote_fakes.py` — песочница и подставные программы; `tests/test_remote_run_*.py`.

---

### Task 1: Команда выполняет сборку здесь

**Files:**
- Create: `bin/remote-run`, `remote_run/{__init__,timing,cli,worktree,commands,here}.py`
- Test: `tests/remote_fakes.py`, `tests/test_remote_run_here.py`

**Interfaces:**
- Produces:

```python
# worktree.py
@dataclass(frozen=True)
class Worktree:
    root: Path          # real path of the worktree
    common_dir: Path    # real path of the shared git directory
class GitError(Exception): ...            # text: git's stderr
def git(args: Sequence[str], cwd: Path, *, env: Mapping[str, str] = {}, input: bytes | None = None, timeout: float | None = None) -> bytes
def find(cwd: Path) -> Worktree | None    # None outside git
# commands.py
@dataclass(frozen=True)
class Command:
    tool: str                # "gradle" or "cargo"
    argv: tuple[str, ...]    # as the caller wrote it
    program: str             # "gradle", "cargo", or gradlew's path from the root
class Refused(Exception): ...
def resolve(argv: Sequence[str], cwd: Path, root: Path) -> Command
# here.py
def run(argv: Sequence[str], cwd: Path, *, timing: Timing, say: Callable[[str], None]) -> int
# cli.py
def main(argv: Sequence[str] | None = None, *, timing: Timing = Timing()) -> int
# tests/remote_fakes.py
class Sandbox:
    here: Path; there: Path; repo: Path    # home here, home there, git repository
    def write(self, name: str, text: str | bytes) -> Path
    def git(self, *args: str, cwd: Path | None = None) -> str
    def run(self, *args: str, cwd: Path | None = None, env: Mapping[str, str] = {}, stdin: str = "", timing: Timing = FAST) -> CompletedProcess[str]
    def start(self, *args: str, **same) -> Popen[str]
    def finish(self, p: Popen[str], sec: float = 15) -> CompletedProcess[str]
    def wait_for(self, check: Callable[[], object], sec: float = 10) -> None
    def started(self) -> bool
    def sleepers(self) -> list[int]        # live processes the fake build left
    def calls(self) -> list[str]           # working directory of every fake build
```

- Первый коммит песочницы содержит `.gitignore` с `build/` и подставной `gradlew`, на нём стоит тег `v1`. `gradlew` печатает `args: …` и `cwd: …`, в stderr — `note`, дописывает свой каталог в `calls`, копирует `marker` в `build/reports/tests/index.html` и `build/test-results/test/TEST-a.xml`.
- Поведение `gradlew` меняют файлы дерева: `exit-code` — код; `slow` — в конце выполнить `exec sleeper N`; `orphan` — оставить `setsid sleeper 60`, который держит stdout; `print-env` — напечатать окружение. `sleeper` — скрипт Python в песочнице: печатает `tick` раз в 0,2 секунды, его находят по пути в `/proc/*/cmdline`.
- `run` и `start` вызывают `cli.main(…, timing=…)` отдельным процессом с чистым окружением. Вывод идёт в файлы: фоновый процесс с открытым stdout не должен держать тест. `FAST = Timing(probe=2, heartbeat=0.2, silence=1.5, transfer=20, stop_wait=3)`.

- [x] **Step 1: Положить этот план в ветку** — `docs/superpowers/plans/2026-12-29-remote-run.md`, коммит `docs: add remote-run implementation plan`.
- [ ] **Step 2: Написать тесты**

```python
class HereTests(unittest.TestCase):
    def check(self, r, code):
        self.assertEqual((r.returncode, r.stderr.splitlines()[-1]), (code, f"remote-run: exit {code}"))

    def test_runs_here_without_config(self):
        r = self.box.run("--", "./gradlew", "build", "--console=plain")
        self.check(r, 0)
        self.assertIn("args: build --console=plain\n", r.stdout)
        self.assertEqual(r.stderr.count("remote-run: running here: no config"), 1)

    def test_keeps_the_exit_code(self):
        self.box.write("exit-code", "3")
        self.check(self.box.run("--", "./gradlew", "build"), 3)

    def test_accepts_only_build_tools(self):
        alien = shutil.copy(self.box.repo / "gradlew", self.box.here / "gradlew")
        (self.box.repo / "linked").mkdir()
        (self.box.repo / "linked/gradlew").symlink_to(alien)
        for argv in (["rm", "x"], ["sh", "-c", "./gradlew build"], [str(alien), "build"], ["linked/gradlew", "build"], ["./cargo", "test"], ["gradlew"], []):
            with self.subTest(argv=argv):
                self.check(self.box.run("--", *argv), 2)
        self.assertEqual(self.box.calls(), [])

    def test_outside_git_gradlew_of_the_current_directory_runs(self):
        shutil.copy(self.box.repo / "gradlew", self.box.here / "gradlew")
        self.check(self.box.run("--", "./gradlew", "build", cwd=self.box.here), 0)

    def test_signal_reaches_the_command(self):
        self.box.write("slow", "60")
        p = self.box.start("--", "./gradlew", "build")
        self.box.wait_for(self.box.started)
        p.terminate()
        self.check(self.box.finish(p), 143)
        self.assertEqual(self.box.sleepers(), [])

    def test_long_silence_prints_a_line(self):
        self.box.write("slow", "1")
        self.assertIn("remote-run: still running here", self.box.run("--", "./gradlew", "build", timing=Timing(notice=0.3)).stderr)

    def test_launcher_is_executable(self):
        self.check(subprocess.run([REPO_ROOT / "bin/remote-run", "--", "rm"], capture_output=True, text=True), 2)
```

- [ ] **Step 3: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_here.py'`. Expected: `No module named 'remote_run'`.
- [ ] **Step 4: Реализовать модули из Interfaces**
  - `resolve`: `gradle` и `cargo` принимаются только голым именем. `gradlew` — только путём, который после раскрытия ссылок лежит внутри `root`. Остальное — `Refused`. Вне git `root` — текущий каталог.
  - `git()` убирает из окружения переменные из списка `git rev-parse --local-env-vars`: `remote-run` могут вызвать из git-хука.
  - `here.run` наследует stdin, stdout и stderr, передаёт команде SIGINT, SIGTERM и SIGHUP, раз в `timing.notice` пишет `still running here (N min)`.
- [ ] **Step 5: Убедиться, что проходят.** Та же команда. Expected: `OK`.
- [ ] **Step 6: Commit** — `feat(remote-run): run build tools in place through one command`.

### Task 2: Конфиг и тяжёлые команды

**Files:**
- Create: `remote_run/config.py`, `skills/build/references/remote.example.toml`
- Modify: `remote_run/commands.py`, `remote_run/cli.py`, `tests/remote_fakes.py`
- Test: `tests/test_remote_run_commands.py`, `tests/test_remote_run_config.py`

**Interfaces:**
- Consumes: `Command`, `Worktree`, `find`, `Sandbox`.
- Produces:

```python
# config.py — frozen dataclasses; field names and defaults are the keys of the spec's example
class Local: keep_first: bool = True; max_load: float = 0.75; lock: Path = STATE / "slot.lock"
class Machine: name: str; ssh: str; root: str; slots: int = 1; max_load: float = 0.5; min_free_memory_gib: float = 0; min_free_disk_gib: float = 0; max_minutes: float = 60; env: Mapping[str, str] = {}
class Repo: path: Path; gradle: tuple[str, ...] = (); gradle_with = (); cargo = (); local_if: tuple[re.Pattern[str], ...] = (); reports = (); keep = (); pass_env = (); before = ()
class Config:
    local: Local; machines: tuple[Machine, ...]; repos: tuple[Repo, ...]
    def repo_for(self, worktree: Worktree) -> Repo | None    # by the shared git directory
class ConfigError(Exception): ...
def load(path: Path = DEFAULT_PATH) -> Config | None         # None: no file
# commands.py
class Verdict: heavy: bool; reason: str; tasks: tuple[str, ...]
def classify(command: Command, repo: Repo, cwd: Path, root: Path) -> Verdict
# Sandbox
config_path: Path
def config(self, *, local: Mapping = {}, machine: Mapping = {}, repo: Mapping = {}, machines: Sequence[Mapping] = ()) -> None    # machines replace the default one
```

- Конфиг песочницы: машина `laptop`, `ssh = "laptop.example"`, `max_load = 1000` у обеих сторон, чтобы тесты не зависели от настоящей загрузки. Репозиторий `repo` со списками из примера.

- [ ] **Step 1: Написать тесты**

```python
GRADLE_HEAVY = ["build", "check test", ":core:integrationTest", "build checkLicense --console plain", "build --continue -Pa=1 --max-workers 4", "-p app build"]
GRADLE_HERE = ["", "assemble", "bootJar", "checkLicense", "clean build", "spotlessApply check", "build -x test", "build --dry-run", "build -m", "help --task build",
    "test --tests A", "build --write-locks", "build --update-locks a:b", "build --write-verification-metadata sha256", "build --init-script i.gradle", "build -PgoldenWrite=true",
    "build -Pout=/tmp/x", "build -Pout=~/x", "-p ../other build", "build --offline", "build --no-such-option"]
CARGO_HEAVY = ["test", "+nightly test", "--locked test", "test --workspace --no-fail-fast", "test -- --test-threads=1", "clippy --workspace --all-targets -- -D warnings"]
CARGO_HERE = ["build", "fmt", "test --no-run", "test -p core", "test --package core", "test --lib", "test --bin app", "test --test api", "test --example demo", "test some_name", "clippy --fix",
    "test --config net.offline=true", "test --manifest-path x/Cargo.toml", "test --target-dir out", "test --target x86_64-pc-windows-msvc", "test --offline", "test -- /tmp/x"]

def test_tables(self):
    for tool, lines, heavy in (("gradle", GRADLE_HEAVY, True), ("gradle", GRADLE_HERE, False), ("cargo", CARGO_HEAVY, True), ("cargo", CARGO_HERE, False)):
        for line in lines:
            with self.subTest(tool=tool, line=line):
                self.assertIs(self.verdict(tool, line).heavy, heavy)

def test_says_what_decided(self):
    self.assertIn("bootJar", self.verdict("gradle", "build bootJar").reason)
    self.assertEqual(self.verdict("gradle", ":core:test checkLicense").tasks, (":core:test", "checkLicense"))

def test_path_may_leave_the_directory_but_not_the_root(self):
    self.assertTrue(self.verdict("gradle", "-p ../lib build", cwd=self.root / "app").heavy)

def test_member_crate_is_not_the_whole_workspace(self):    # Cargo.toml in the root and in crates/a
    self.assertFalse(self.verdict("cargo", "test", cwd=self.root / "crates/a").heavy)
    self.assertTrue(self.verdict("cargo", "test --workspace", cwd=self.root / "crates/a").heavy)
```

```python
def test_example_is_valid(self):
    c = load(REPO_ROOT / "skills/build/references/remote.example.toml")
    m = c.machines[0]
    self.assertEqual((c.local.keep_first, c.local.max_load), (True, 0.75))
    self.assertEqual((m.name, m.slots, m.max_load, m.min_free_memory_gib, m.min_free_disk_gib, m.max_minutes), ("laptop", 1, 0.5, 16, 100, 60))

def test_error_names_the_place(self):
    for text, word in (("[local]\nmax_lod = 1", "max_lod"), ('[[machine]]\nname = "a"\nroot = "~/r"', "ssh"), ('[[machine]]\nname = "a"\nssh = "h"\nroot = "/"', "root"),
                       ('[[repo]]\npath = "relative"', "path"), ('[[repo]]\npath = "/x"\nlocal_if = ["("]', "local_if"), ('[[repo]]\npath = "/x"\ncargo = "test"', "cargo")):
        with self.subTest(text=text), self.assertRaisesRegex(ConfigError, word):
            load(self.box.write("c.toml", text))

def test_worktree_belongs_to_the_repository_and_a_clone_does_not(self):
    self.box.git("worktree", "add", "-q", str(self.box.here / "wt"))
    self.box.git("clone", "-q", str(self.box.repo), str(self.box.here / "clone"))
    c = load(self.box.config_path)
    self.assertIsNotNone(c.repo_for(find(self.box.here / "wt")))
    self.assertIsNone(c.repo_for(find(self.box.here / "clone")))

def test_broken_config_and_old_python_do_not_stop_the_run(self):
    with mock.patch("remote_run.config.tomllib", None), self.assertRaisesRegex(ConfigError, "3.11"):
        load(self.box.config_path)
    self.box.config_path.write_text("[local")
    r = self.box.run("--", "./gradlew", "build")
    self.assertEqual(r.returncode, 0)
    self.assertIn("remote-run: config error:", r.stderr)
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_co*.py'`. Expected: `cannot import name 'classify'`.
- [ ] **Step 3: Реализовать `classify` на белых списках**, всё вне списков — здесь
  - Gradle без значения: `--continue --parallel --build-cache --configuration-cache --configure-on-demand --daemon --scan --watch-fs` и их формы `--no-…`; `--rerun --rerun-tasks --refresh-dependencies --stacktrace --full-stacktrace --info --debug --quiet --warn --profile -s -S -i -d -q -w`.
  - Gradle со значением: `--console --warning-mode --max-workers --priority --configuration-cache-problems --project-dir -p --project-prop -P --system-prop -D`, слитно, через `=` или отдельным словом.
  - Cargo без значения: `--workspace --all --all-targets --all-features --no-default-features --release -r --locked --no-fail-fast --keep-going --verbose -v -vv --quiet -q --no-deps`; со значением: `--features -F --profile --jobs -j --color --message-format --exclude`. Без `--workspace` команда тяжёлая, только если выше текущего каталога внутри дерева нет другого `Cargo.toml`.
  - Путь ищется в каждом аргументе, в том числе после `--` и внутри `ключ=значение`: `/…` и `~…` — здесь, `..` — здесь, если выводит за корень.
  - `local_if` применяется через `re.search` к каждому аргументу отдельно.
- [ ] **Step 4: Реализовать `load`.** Неизвестный ключ, неверный тип, повтор имени машины, `root` пустой, `/` или `~` — `ConfigError` с названием ключа. Другая система или нет `tomllib` — тоже `ConfigError`. `~` в `lock` и `path` раскрывается здесь, в `root` — на той машине.
- [ ] **Step 5: Подключить к `cli.py`.** Причины после `running here:` — `no config`, `config error: …`, `this repository is not in the config`, `not a heavy command: …`.
- [ ] **Step 6: Убедиться, что проходят**, и **Commit** — `feat(remote-run): read the config and tell heavy commands from light ones`.

### Task 3: Место на рабочей станции

**Files:**
- Create: `remote_run/helper.py`
- Modify: `remote_run/cli.py`, `tests/remote_fakes.py`
- Test: `tests/test_remote_run_slot.py`

**Interfaces:**
- Consumes: `Config.local`, `Verdict`.
- Produces:

```python
# helper.py
class FileLock:
    def __init__(self, path: str) -> None
    def acquire(self, *, shared: bool = False, wait: float = 1.0) -> bool
    def read(self) -> str
    def write(self, text: str) -> None
    def release(self, *, remove: bool = False) -> None
# Sandbox
def busy_here(self) -> ContextManager[None]    # another process holds [local] lock
def slot_taken(self) -> bool
```

- [ ] **Step 1: Написать тесты**

```python
def test_heavy_run_holds_the_slot_until_it_ends(self):
    self.box.write("slow", "60")
    p = self.box.start("--", "./gradlew", "build")
    self.box.wait_for(self.box.started)
    self.assertTrue(self.box.slot_taken())
    p.terminate(); p.wait(10)
    self.assertFalse(self.box.slot_taken())

def test_process_left_behind_does_not_hold_the_slot(self):
    self.box.write("orphan", "")
    self.box.run("--", "./gradlew", "build")
    self.assertEqual((len(self.box.sleepers()), self.box.slot_taken()), (1, False))

def test_light_command_takes_no_slot(self):
    self.box.write("slow", "60")
    p = self.box.start("--", "./gradlew", "test", "--tests", "A")
    self.box.wait_for(self.box.started)
    self.assertFalse(self.box.slot_taken())
    p.terminate(); p.wait(10)

def test_inside_exclusive_the_lock_is_not_taken_twice(self):
    with self.box.busy_here():
        r = self.box.run("--", "./gradlew", "build", env={"HERDR_REVIEW_EXCLUSIVE": "1"})
    self.assertEqual(r.returncode, 0)
    self.assertIn("running here: inside herdr-review exclusive", r.stderr)

def test_removed_lock_file_does_not_let_two_in(self):
    a, b, c = (FileLock(str(self.box.here / "x.lock")) for _ in range(3))
    self.assertTrue(a.acquire())
    got = []
    t = threading.Thread(target=lambda: got.append(b.acquire(wait=3)))
    t.start(); time.sleep(0.3); a.release(remove=True); t.join()
    self.assertEqual((got, c.acquire(wait=0)), ([True], False))

def test_shared_holders_keep_the_exclusive_one_out(self):
    a, b, c = (FileLock(str(self.box.here / "y.lock")) for _ in range(3))
    self.assertEqual((a.acquire(shared=True), b.acquire(shared=True), c.acquire(wait=0)), (True, True, False))
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_slot.py'`. Expected: `cannot import name 'FileLock'`.
- [ ] **Step 3: Реализовать `FileLock`** на `flock`: файл 0600, каталог 0700, `O_CLOEXEC`. Взяв блокировку, сравнить inode открытого файла с тем, что лежит по пути; не совпали — открыть заново. Файл `[local] lock` не писать и не удалять: он может принадлежать `herdr-review`.
- [ ] **Step 4: Подключить к `cli.py`:** тяжёлая команда занимает место, если оно свободно; `--here` тоже; внутри `exclusive` — нет.
- [ ] **Step 5: Убедиться, что проходят**, и **Commit** — `feat(remote-run): keep one heavy run per workstation slot`.

### Task 4: Снимок дерева и отправка

**Files:**
- Create: `remote_run/snapshot.py`
- Modify: `remote_run/worktree.py`
- Test: `tests/test_remote_run_snapshot.py`

**Interfaces:**
- Consumes: `git()`, `Worktree`.
- Produces:

```python
# worktree.py
def slug(path: PurePath) -> str                      # "<name>-<8 hex of SHA-256 of the full path>", only [A-Za-z0-9_-], name cut to 40
def names(worktree: Worktree) -> tuple[str, str]     # (repository, worktree)
# snapshot.py
@dataclass(frozen=True)
class Part: path: str; commit: str; head: str; source: Path    # path "" is the tree itself
@dataclass(frozen=True)
class Snapshot: parts: tuple[Part, ...]; absent: tuple[str, ...]    # parents first; absent: submodules not initialised here
class Unsupported(Exception): ...                    # the run stays here; text: why
def take(worktree: Worktree, store: Path) -> Snapshot
def push(part: Part, store: Path, url: str, tree: str, *, ssh: Sequence[str] = ("ssh",), timeout: float) -> None    # GitError on failure
```

- [ ] **Step 1: Написать тесты.** `sent()` делает снимок, отправляет в bare-репозиторий и читает файлы оттуда через `ls-tree -rz` и `cat-file blob`.

```python
def test_bytes_arrive_as_they_are(self):
    self.box.write(".gitattributes", "* text=auto\n*.bat text eol=crlf\n"); self.box.write("hidden", "old"); self.box.write("gone", "x"); self.box.write(".gitignore", "build/\n*.local\n")
    self.box.git("add", "-A"); self.box.git("commit", "-qm", "base"); self.box.git("update-index", "--assume-unchanged", "hidden")
    self.box.write("hidden", "new"); self.box.write("crlf.txt", "a\r\nb\r\n"); self.box.write("lf.bat", "a\n"); self.box.write("Папка с пробелом/файл.txt", "й")
    self.box.write("forced.local", "f"); self.box.git("add", "-f", "forced.local"); self.box.write("secret.local", "s"); self.box.write("build/cache", "c"); (self.box.repo / "gone").unlink()
    files = self.sent()
    self.assertEqual((files["hidden"], files["crlf.txt"], files["lf.bat"], files["Папка с пробелом/файл.txt"], files["forced.local"]), (b"new", b"a\r\nb\r\n", b"a\n", "й".encode(), b"f"))
    self.assertTrue({"gone", "secret.local", "build/cache"}.isdisjoint(files))

def test_nothing_changes_here(self):      # state(): status, hash of the index file, refs, count-objects
    self.box.write("new", "1"); before = self.state(); self.sent()
    self.assertEqual(self.state(), before)

def test_linked_worktree_sends_its_own_files(self):
    self.box.git("worktree", "add", "-q", str(self.box.here / "wt")); (self.box.here / "wt/only-there").write_text("1")
    self.assertIn("only-there", self.sent(worktree=self.box.here / "wt")); self.assertNotIn("only-there", self.sent())

def test_clean_tree_sends_head(self):
    self.assertEqual(self.take().parts[0].commit, self.box.git("rev-parse", "HEAD").strip())

def test_submodules(self):                # lib: unpublished commit and an edit; off: not initialised
    snap = self.take()
    self.assertEqual(([p.path for p in snap.parts], snap.absent), (["", "lib"], ("off",)))
    self.assertEqual(self.sent(part="lib")["a"], b"edited")
    self.assertNotIn("unpublished", self.box.git("log", "--all", "--format=%s", cwd=self.lib_origin))

def test_what_stays_here(self):           # each state in its own sandbox
    for prepare, word in ((self.lfs_attribute, "filter"), (self.sparse_checkout, "sparse"), (self.no_commits, "commit"), (self.embedded_repository, "embedded"), (self.big_dump, "java_pid1.hprof")):
        with self.subTest(word=word), self.assertRaisesRegex(Unsupported, word):
            prepare(); self.take()

def test_environment_of_a_git_hook_does_not_leak(self):
    with mock.patch.dict(os.environ, GIT_DIR=str(self.other / ".git"), GIT_INDEX_FILE=str(self.other / ".git/index")):
        self.assertIn("gradlew", self.sent())

def test_push_drops_removed_tags_and_keeps_other_snapshots(self):
    self.push_as("one"); self.box.git("tag", "-d", "v1"); self.push_as("two")
    self.assertEqual(self.refs(), ["refs/snapshots/one", "refs/snapshots/two"])
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_snapshot.py'`. Expected: `No module named 'remote_run.snapshot'`.
- [ ] **Step 3: Реализовать снимок по проверенной последовательности.** Сначала submodule, снизу вверх; `$EMPTY` — `git hash-object -t tree /dev/null`; автор и коммиттер задаются в окружении; `ssh` передаётся через `GIT_SSH_COMMAND`.

```sh
export GIT_INDEX_FILE=$store/index GIT_OBJECT_DIRECTORY=$store/objects GIT_ALTERNATE_OBJECT_DIRECTORIES=$common_dir/objects
G="git -C $w --attr-source=$EMPTY -c core.autocrlf=false -c core.fsmonitor=false -c core.splitIndex=false -c submodule.recurse=false -c commit.gpgsign=false"
$G read-tree HEAD; $G add -A
# files of the real index, ignored ones too, but not gitlinks:
$G update-index --add --remove -z --stdin
$G update-index --cacheinfo 160000,<snapshot>,<path>        # every initialised submodule
$G commit-tree $($G write-tree) -p HEAD -m snapshot         # or HEAD itself when the trees are equal
$G push -q --force --prune --no-verify --recurse-submodules=no $url "+$commit:refs/snapshots/$tree" '+refs/tags/*:refs/tags/*'
```

- [ ] **Step 4: Реализовать отказы до чтения файлов.** Фильтр — `git check-attr -z --stdin filter` по `ls-files --cached --others --exclude-standard`. Размер — сумма `lstat` неотслеживаемых файлов больше 256 МиБ, в причине самый большой. Вложенный репозиторий — gitlink, который появился после `add -A` и которого нет в настоящем индексе.
- [ ] **Step 5: Убедиться, что проходят**, и **Commit** — `feat(remote-run): snapshot a worktree byte for byte without touching it`.

### Task 5: Помощник и опрос машин

**Files:**
- Create: `remote_run/machine.py`
- Modify: `remote_run/helper.py`, `remote_run/cli.py`, `tests/remote_fakes.py`
- Test: `tests/test_remote_run_machine.py`

**Interfaces:**
- Consumes: `Machine`, `FileLock`, `names`.
- Produces:

```python
# helper.py
class Channel:                             # frame: 1 byte kind, 4 bytes length (big endian), payload
    def __init__(self, reader: BinaryIO, writer: BinaryIO) -> None
    def send(self, kind: bytes, payload: bytes = b"") -> None    # one lock for all threads, flush
    def send_json(self, message: dict) -> None                   # kind b"J"
    def receive(self) -> tuple[bytes, bytes] | None              # None: end of the channel
def discharging(power_supply: str = "/sys/class/power_supply") -> bool
def probe(request: dict) -> dict
def main() -> None                         # sys.argv[2]: "probe" or "run"
# machine.py
SSH: tuple[str, ...]
def open_helper(machine: Machine, mode: str, *, service: Sequence[str] = ()) -> Popen[bytes]    # service: systemd-run prefix
@dataclass(frozen=True)
class Probe: machine: Machine; error: str | None = None; load: float = 0; cpus: int = 1; memory_gib: float = 0; disk_gib: float = 0; reclaimable_gib: float = 0; discharging: bool = False; slots_free: int = 0; tree_busy: bool = False; java_ok: bool = True; service_ok: bool = True; git: str = ""
def probe_all(machines: Sequence[Machine], *, repo: str = "", tree: str = "", java_home: str | None = None, timeout: float) -> list[Probe]
def unfit_reason(probe: Probe) -> str | None
```

- Песочница получает «другую машину»: `there` — её HOME, `there/bin` — первый в её PATH. Подставной `ssh` гонит байты через себя и выполняет команду через `sh` там; `unreachable.example` отвечает `Connection timed out` и 255, `silent.example` молчит. `systemd-run` записывает аргументы, держит метку `units/ИМЯ` и после конца команды гасит всех потомков (`PR_SET_CHILD_SUBREAPER`). `systemctl --user` знает `is-active` и `is-system-running`. `cargo` и JDK — заглушки с версиями.

- [ ] **Step 1: Написать тесты**

```python
def test_every_condition_has_its_reason(self):     # FIT: load 0.2 of 12, 42 GiB memory, 800 GiB disk; limits 0.5, 16, 100
    self.assertIsNone(unfit_reason(FIT))
    for change, word in (({"load": 6.0}, "load"), ({"memory_gib": 15.9}, "memory"), ({"disk_gib": 60, "reclaimable_gib": 30}, "disk"), ({"discharging": True}, "battery"), ({"slots_free": 0}, "slot"),
                         ({"tree_busy": True}, "worktree"), ({"java_ok": False}, "JAVA_HOME"), ({"service_ok": False}, "systemd"), ({"git": "2.39.5"}, "2.41"), ({"error": "no answer in 5 s"}, "no answer")):
        with self.subTest(change=change):
            self.assertIn(word, unfit_reason(replace(FIT, **change)))
    self.assertIsNone(unfit_reason(replace(FIT, disk_gib=60, reclaimable_gib=50)))

def test_mouse_battery_is_not_the_laptop_battery(self):    # supply(): one directory of /sys/class/power_supply
    self.supply("mouse", type="Battery", scope="Device", status="Discharging")
    self.assertFalse(discharging(self.sysfs))
    self.supply("BAT0", type="Battery", status="Discharging")
    self.assertTrue(discharging(self.sysfs))

def test_silent_machines_cost_one_timeout_together(self):
    started = time.monotonic()
    silent, unreachable, laptop = probe_all([SILENT, UNREACHABLE, LAPTOP], timeout=1.5)
    self.assertLess(time.monotonic() - started, 3)
    self.assertIn("no answer", silent.error)
    self.assertIn("Connection timed out", unreachable.error)
    self.assertEqual((laptop.error, laptop.cpus), (None, os.cpu_count()))

def test_helper_keeps_python_39_syntax(self):
    ast.parse((REPO_ROOT / "remote_run/helper.py").read_text(), feature_version=(3, 9))

def test_status_shows_every_machine(self):
    self.box.config(machines=[{"name": "laptop"}, {"name": "far", "ssh": "unreachable.example"}])
    r = self.box.run("status")
    self.assertEqual(r.returncode, 0)
    self.assertRegex(r.stdout, r"laptop: fits.*\nfar: .*Connection timed out")
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_machine.py'`. Expected: `No module named 'remote_run.machine'`.
- [ ] **Step 3: Реализовать соединение**
  - `SSH = ssh -T -o BatchMode=yes -o ConnectTimeout=5 -o ControlMaster=no -o ControlPath=none -o ClearAllForwardings=yes -o ForwardAgent=no -o RemoteCommand=none -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o Compression=yes`.
  - Там запускается `python3 -I -c 'import sys;n=int(sys.argv[1]);exec(compile(sys.stdin.buffer.read(n),"remote-run-helper","exec"))' ДЛИНА РЕЖИМ`, первым в stdin идёт текст `helper.py`. Дальше читать только из `sys.stdin.buffer`: Python уже забрал в буфер начало кадров.
- [ ] **Step 4: Реализовать `probe`.** Загрузка — `os.getloadavg()[0]`; память — `MemAvailable`; диск — ближайший существующий родитель `root`; освобождаемое — сумма `bytes` из `trees/*.json` незанятых папок, кроме своей; батареи с `scope=Device` не считаются. `JAVA_HOME` из `env` машины важнее переданного.
- [ ] **Step 5: Реализовать `remote-run status`:** строка про рабочую станцию, по строке на машину — `fits` или причина.
- [ ] **Step 6: Убедиться, что проходят**, и **Commit** — `feat(remote-run): probe other machines over ssh`.

### Task 6: Папка worktree на другой машине

**Files:**
- Modify: `remote_run/helper.py`
- Test: `tests/test_remote_run_tree.py`

**Interfaces:**
- Consumes: `take`, `push`, `names`, `FileLock`.
- Produces:

```python
class NotStarted(Exception): ...           # the run has not begun; text: why
class Store:                               # layout under <root>, see the spec
    def __init__(self, root: str, repo: str, tree: str) -> None
    tree_dir: str
    def bare(self, part: str) -> str       # creates it when missing
def reserve(store: Store, slots: int, unit: str, stop_wait: float) -> list[FileLock]
def make_room(store: Store, min_free_bytes: int, now: float) -> None
def lay_out(store: Store, parts: Sequence[dict], absent: Sequence[str], keep: Sequence[str]) -> str | None    # why the folder was rebuilt
def remember(store: Store, source: str, now: float) -> None    # trees/<tree>.json: path, used, bytes
```

- [ ] **Step 1: Написать тесты.** `transfer()` делает `take`, `push` и `lay_out` на одной машине, `tree` — получившаяся папка.

```python
def test_status_and_version_are_the_same_as_here(self):
    for prepare in (self.nothing, self.only_a_new_file, self.edits_deletion_crlf_and_dirty_submodule):
        with self.subTest(state=prepare.__name__):
            prepare(); self.transfer()
            self.assertEqual(self.files(self.tree), self.files(self.box.repo))
            for command in (["status", "--porcelain"], ["describe", "--tags", "--dirty"], ["rev-parse", "HEAD"]):
                self.assertEqual(self.box.git(*command, cwd=self.tree), self.box.git(*command))

def test_leftovers_go_and_caches_stay(self):     # an edited tracked file, an ignored stale file, a nested repository, build/cache
    self.transfer(); self.leave_traces(); self.transfer()
    self.assertEqual(self.files(self.tree), self.files(self.box.repo))
    self.assertTrue((self.tree / "build/cache").exists())

def test_file_unchanged_between_runs_keeps_its_time(self):
    self.box.write("a", "edited"); self.transfer(); before = (self.tree / "a").stat().st_mtime_ns
    self.box.write("b", "edited"); self.transfer()
    self.assertEqual((self.tree / "a").stat().st_mtime_ns, before)

def test_interrupted_transfer_heals_itself(self):
    self.transfer(); (self.tree / "build").mkdir(exist_ok=True); (self.tree / "build/cache").touch(); (self.tree / ".git/index.lock").touch()
    self.assertIsNone(self.transfer()); self.assertTrue((self.tree / "build/cache").exists())
    (self.tree / ".git/HEAD").unlink()
    self.assertIsNotNone(self.transfer()); self.assertEqual(self.files(self.tree), self.files(self.box.repo))

def test_damaged_folder_never_reaches_a_repository_above(self):    # root lies inside a git repository with an edit and a new file
    above = self.repository_above(); before = self.files(above, skip="cache"); self.transfer()
    (self.tree / ".git/HEAD").unlink(); self.transfer()
    self.assertEqual(self.files(above, skip="cache"), before)

def test_submodule_dropped_here_disappears_there(self):
    self.transfer(); self.box.git("submodule", "deinit", "-f", "lib"); self.transfer()
    self.assertEqual(os.listdir(self.tree / "lib"), [])

def test_one_worktree_one_run(self):
    reserve(self.store("a"), 2, "u1", 0)
    for tree, word in (("a", "worktree"), ("b", None), ("c", "slot")):
        with self.subTest(tree=tree):
            self.assert_reserve(tree, word)      # None: succeeds

def test_waits_until_the_previous_service_is_gone(self):
    self.unit("old").touch(); self.lock_file("a").write_text("old")
    with self.assertRaisesRegex(NotStarted, "previous run"): reserve(self.store("a"), 1, "new", 0.3)
    self.unit("old").unlink(); reserve(self.store("a"), 1, "new", 0.3)

def test_old_folders_go_first_and_busy_ones_stay(self):    # folders used 8 days, 2 days and 1 day ago; the 2-day one is locked
    make_room(self.store("current"), 0, NOW); self.assertEqual(self.folders(), ["1d", "2d", "current"])
    with self.assertRaisesRegex(NotStarted, "disk"): make_room(self.store("current"), 10**18, NOW)
    self.assertEqual((self.folders(), self.snapshot_refs()), (["2d", "current"], ["2d", "current"]))
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_tree.py'`. Expected: `cannot import name 'Store'`.
- [ ] **Step 3: Реализовать `lay_out` по проверенной последовательности**, родитель раньше submodule

```sh
# explicit directories: with a damaged .git, plain `git -C` would find a repository above and clean that one
G="git --git-dir=$dir/.git --work-tree=$dir -C $dir --attr-source=$EMPTY -c core.autocrlf=false -c core.hooksPath=/dev/null -c submodule.recurse=false -c gc.auto=0"
[ -d $dir/.git ] || { git init -q $dir; echo $bare/objects > $dir/.git/objects/info/alternates; }
rm -f $dir/.git/*.lock                                      # the folder is under our lock
$G fetch -q --force --prune --no-write-fetch-head $bare '+refs/tags/*:refs/tags/*'
$G reset -q --mixed refs/remote-run/snapshot                # index of the previous snapshot, if any: unchanged files are not rewritten
$G checkout -q --force --detach $commit && $G update-ref refs/remote-run/snapshot $commit
$G clean -ffdxq -e build/                                   # every name from keep, with a slash
# all parts ready: HEAD = $commit and `status --porcelain --ignore-submodules=none` is empty in each; then
$G reset -q --mixed $head
```

  Папки из `absent` стираются и создаются пустыми. Если шаг или проверка не удались, папка дерева стирается и всё повторяется один раз с нуля; вернуть причину. Вторая неудача — `NotStarted`.
- [ ] **Step 4: Реализовать `reserve`, `make_room`, `remember`.** В файл блокировки пишется имя службы; взявший блокировку до `stop_wait` ждёт, пока прежняя служба перестанет быть активной. Папки старше 7 дней удаляются всегда, остальные — от самых давних, пока не хватит места; вместе с папкой уходят её снимок, `.json` и блокировка. Bare создаётся с `core.hooksPath=/dev/null` и `receive.autogc=false`.
- [ ] **Step 5: Убедиться, что проходят**, и **Commit** — `feat(remote-run): lay out the snapshot in a lasting folder on the other machine`.

### Task 7: Прогон, связь и отмена

**Files:**
- Create: `remote_run/session.py`
- Modify: `remote_run/helper.py`, `remote_run/cli.py`, `tests/remote_fakes.py`
- Test: `tests/test_remote_run_session.py`

**Interfaces:**
- Consumes: всё из Tasks 4–6.
- Produces: `remote-run --on ИМЯ -- …` для одной машины, без перехода на другие.

```python
# session.py
@dataclass(frozen=True)
class Job: worktree: Worktree; repo: Repo; command: Command; cwd: Path; snapshot: Snapshot; store: Path; fresh: bool
@dataclass(frozen=True)
class Outcome: state: str; code: int = 75; reason: str = ""; transfer_sec: float = 0; run_sec: float = 0    # state: "finished", "not started", "lost"
class Cancelled(Exception): signum: int
def forwarded(environ: Mapping[str, str], pass_env: Sequence[str]) -> tuple[dict[str, str], list[str]]    # values, names held back
def run_on(machine: Machine, job: Job, timing: Timing, say: Callable[[str], None]) -> Outcome
# helper.py
def toolchain(tool: str, argv: Sequence[str], cwd: str, env: Mapping[str, str]) -> str | None    # "cargo 1.93.1", "JDK 25"; used on both sides
# Sandbox
def cut(self) -> None                 # ssh dies
def freeze(self) -> None              # ssh stops passing data without closing anything
def service_args(self) -> list[str]   # what systemd-run was given
def tree(self) -> Path                # folder of the worktree on the other machine
```

- Сообщения `J` отсюда: `run` (раскладка, место, лимиты), после отправки — `go` (части, каталог, команда, окружение, `keep`, `before`, `reports`, версия инструмента), в конце — `done`; кадр `H` — сигнал жизни. Оттуда: `ready` с путями bare, `refused` с причиной, `started`, `timeout`, `exit` с кодом, `reports`, `end`; кадры `O` и `E` — вывод, `T` — архив.

- [ ] **Step 1: Написать тесты.** `on()` вызывает `remote-run --on laptop -- ./gradlew build`.

```python
def test_output_code_and_paths_look_local(self):
    self.box.write("exit-code", "3"); self.box.write("app/x", "")
    r = self.box.run("--on", "laptop", "--", "../gradlew", "build", cwd=self.box.repo / "app")
    self.assertEqual((r.returncode, r.stderr.splitlines()[-1]), (3, "remote-run: exit 3"))
    self.assertIn(f"args: build --no-daemon\ncwd: {self.box.repo}/app\n", r.stdout)
    self.assertIn("note\n", r.stderr); self.assertNotIn("note", r.stdout)
    self.assertEqual(r.stderr.count('remote-run: running on "laptop"'), 1)
    self.assertEqual(self.box.calls(), [f"{self.box.tree()}/app"])

def test_environment(self):
    self.box.write("print-env", ""); self.box.config(repo={"pass_env": ["APP_TOKEN"]}, machine={"env": {"TZ": "UTC"}})
    r = self.on(env={"TZ": "Asia/Tokyo", "ORG_GRADLE_PROJECT_a": "1", "ORG_GRADLE_PROJECT_repoPassword": "p", "CARGO_HOME": "/c", "RUSTROVER_VM_OPTIONS": "r", "APP_TOKEN": "t", "OTHER": "o"})
    for line in ("TZ=UTC", "ORG_GRADLE_PROJECT_a=1", "APP_TOKEN=t"): self.assertIn(line + "\n", r.stdout)
    for name in ("repoPassword", "CARGO_HOME", "RUSTROVER", "OTHER"): self.assertNotIn(name, r.stdout)
    self.assertRegex(r.stderr, r"passing .*ORG_GRADLE_PROJECT_a.*held back: .*ORG_GRADLE_PROJECT_repoPassword")

def test_service_limits(self):
    self.on()
    for limit in ("TimeoutStopSec=10", "Nice=10", "CPUWeight=30", "RuntimeMaxSec=3615"): self.assertIn(limit, self.box.service_args())

def test_nothing_before_the_start_is_a_result(self):     # each case: config or stubs that break one thing there
    for prepare, word in ((self.failing_before, "before"), (self.jdk_17_there_25_here, "JDK 17"), (self.no_java_there, "java"), (self.cargo_1_90_there, "cargo 1.90")):
        with self.subTest(word=word):
            r = prepare()
            self.assertEqual((r.returncode, self.box.calls()), (75, []))
            self.assertRegex(r.stderr, f'"laptop" did not start: .*{word}')

def test_nothing_is_left_there(self):                    # slow and orphan are set; each in its own sandbox
    for how, code in ((signal.SIGTERM, 143), (signal.SIGKILL, -9), ("cut", 75), ("freeze", 75), ("close stdout", 141)):
        with self.subTest(how=how):
            p = self.start_and_break(how)
            self.box.wait_for(lambda: not self.box.sleepers())
            self.assertEqual(self.finish(p).returncode, code)       # after freeze the test cuts ssh first

def test_time_limit(self):
    self.box.config(machine={"max_minutes": 0.02}); self.box.write("slow", "60")
    r = self.on()
    self.assertEqual(r.returncode, 75); self.assertIn("max_minutes", r.stderr); self.box.wait_for(lambda: not self.box.sleepers())

def test_long_silence_prints_a_line(self):
    self.box.write("slow", "1")
    self.assertIn('remote-run: still running on "laptop"', self.on(timing=replace(FAST, notice=0.3)).stderr)

@unittest.skipUnless(user_systemd_works(), "needs a systemd user manager")
def test_real_systemd_kills_what_left_the_session(self): ...    # SIGKILL case above with the real systemd-run
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_session.py'`. Expected: `No module named 'remote_run.session'`.
- [ ] **Step 3: Реализовать помощника (`run`)**
  - Служба: `systemd-run --user --pipe --wait --collect --quiet --unit=build-forge-<дерево>-<8 hex>` со свойствами из теста; `RuntimeMaxSec` на 15 секунд больше `max_minutes`, раньше останавливает сам помощник и сообщает `timeout`.
  - Поток чтения следит за каналом с первой секунды: конец канала или тишина дольше `silence` — `os._exit(75)`, остальное гасит systemd. После `done` он не следит.
  - Порядок: `reserve`, `make_room`, `--fresh`, `ready`; после `go` — `lay_out`, сверка `toolchain`, `before` в корне дерева, `started`, команда; после `done` — `remember` и `git gc --auto` в bare-репозиториях.
  - `toolchain` возвращает `None`, когда версию узнать не удалось: тогда сверки нет. Программы там нет вовсе — `NotStarted`.
  - Окружение команды собирается с нуля: свои пути той машины (`HOME USER LOGNAME SHELL PATH TMPDIR XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS DOCKER_HOST JAVA_HOME ANDROID_HOME GRADLE_USER_HOME CARGO_HOME RUSTUP_HOME`), переданные отсюда, `env` машины; `RUSTUP_AUTO_INSTALL=0`.
  - Когда команда закончилась, её вывод дочитывается не дольше 2 секунд: фоновый процесс может держать stdout.
- [ ] **Step 4: Реализовать `run_on` и `forwarded`**
  - `forwarded`: имена и группы из дизайна, `RUST*` — только `RUST_*`, `RUSTC*`, `RUSTDOC*`, `RUSTFLAGS`, `RUSTUP_TOOLCHAIN`; без `CARGO_HOME`, `CARGO_TARGET_DIR`, `CARGO_BUILD_TARGET_DIR`, `CARGO_INSTALL_ROOT` и секретов. Печатается одна строка `passing A, B; held back: C`, только имена.
  - Отдельный поток раз в `heartbeat` шлёт `H` и раз в `notice` пишет `still running on "ИМЯ" (N min)`. Отправка дольше `transfer` секунд — `not started`.
  - Путь дерева заменяется в потоке байтов; хвост куска, похожий на начало пути, ждёт следующего куска.
  - SIGINT, SIGTERM, SIGHUP и закрытый stdout закрывают канал и ssh. Обрыв до `started` — `not started`, после — `lost`, после `exit` — `finished` с полученным кодом.
- [ ] **Step 5: Убедиться, что проходят**, и **Commit** — `feat(remote-run): run a build on another machine and never leave it behind`.

### Task 8: Отчёты

**Files:**
- Create: `remote_run/reports.py`
- Modify: `remote_run/helper.py`, `remote_run/session.py`, `remote_run/cli.py`
- Test: `tests/test_remote_run_reports.py`

**Interfaces:**
- Consumes: `Channel`, `FileLock`, `Worktree`.
- Produces:

```python
# helper.py
def changed(tree: str, patterns: Sequence[str], since_ns: int) -> list[str]    # directories, relative
# reports.py
def receive(stream: BinaryIO, dirs: Sequence[str], worktree: Worktree, lock: FileLock, aside: Path) -> list[str]    # directories left in `aside`
```

- [ ] **Step 1: Написать тесты**

```python
def test_reports_come_back_after_success_and_failure(self):
    for code in ("0", "1"):
        self.box.write("exit-code", code); self.box.write("marker", f"run {code}"); self.box.write("build/reports/old.html", "")
        self.on()
        self.assertEqual((self.box.repo / "build/reports/tests/index.html").read_text(), f"run {code}")
        self.assertFalse((self.box.repo / "build/reports/old.html").exists())

def test_only_directories_touched_by_this_run(self):
    self.assertEqual(self.changed_after_touching("a/build/reports"), ["a/build/reports"])    # b/build/reports is older

def test_unsafe_place_keeps_reports_aside(self):     # not ignored by git; build is a symlink; another run is going in this worktree
    for prepare in (self.not_ignored, self.linked_build, self.busy_worktree):
        with self.subTest(case=prepare.__name__):
            before = prepare(); r = self.on()
            self.assertEqual(self.local_reports(), before)
            self.assertTrue((self.aside_from(r.stderr) / "build/reports/tests/index.html").exists())

def test_archive_cannot_leave_its_directories(self):
    for member in ("../evil", "/tmp/evil", "build/other/x", "link -> /etc"):
        with self.subTest(member=member): self.assertEqual(self.receive_archive(member), [])    # files written outside dirs

def test_lost_connection_keeps_the_code_and_the_old_report(self):    # ssh dies after 1 MB of a 5 MB report
    r = self.run_with_cut_report()
    self.assertEqual(r.returncode, 0); self.assertIn("reports were not delivered", r.stderr); self.assertEqual(self.local_reports(), self.old)
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_reports.py'`. Expected: `No module named 'remote_run.reports'`.
- [ ] **Step 3: Реализовать `changed`.** Каталог изменён, если внутри есть запись с `st_ctime_ns >= since_ns`. Метка — ctime файла, созданного на той же файловой системе прямо перед стартом: часы процесса опережают ctime на несколько миллисекунд. Обход — `os.walk` без `.git`, `node_modules` и вложенного в найденное; `**/` в начале шаблона — любая глубина, включая корень.
- [ ] **Step 4: Реализовать `receive`.** Архив распаковывается в соседний каталог `.<имя>.remote-run-<прогон>`, затем переименованием встаёт на место прежнего. Принимаются только файлы и каталоги внутри `dirs`. Условия замены — из раздела дизайна «Результат»; `git check-ignore` спрашивается из ближайшего существующего родителя и для соседнего каталога тоже. Не выполнены — распаковка в `aside`, путь печатается; папки в `reports/` старше 7 дней удаляются.
- [ ] **Step 5: Прогон на месте держит `trees/<дерево>.lock` как общий**, замена отчётов берёт его исключительно, без ожидания. После прогона там печатаются `reports copied into this worktree` и `built files here are the old ones`.
- [ ] **Step 6: Убедиться, что проходят**, и **Commit** — `feat(remote-run): bring reports back to their usual place`.

### Task 9: Выбор машины, журнал и `--explain`

**Files:**
- Create: `remote_run/journal.py`
- Modify: `remote_run/cli.py`
- Test: `tests/test_remote_run_flow.py`

**Interfaces:**
- Consumes: `probe_all`, `unfit_reason`, `run_on`, `here.run`, `FileLock`.
- Produces: полная командная строка из дизайна и

```python
# journal.py
def append(record: Mapping[str, object]) -> None    # time, repo, tree, tasks, where, reason, skipped, slot, transfer_sec, run_sec, code
def last(count: int) -> list[dict]
```

- [ ] **Step 1: Написать тесты.** `BUILD = ("--", "./gradlew", "build")`.

```python
def test_first_stays_and_second_leaves(self):
    self.assertIn("running here", self.box.run(*BUILD).stderr)
    with self.box.busy_here(): self.assertIn('running on "laptop"', self.box.run(*BUILD).stderr)

def test_what_never_leaves(self):
    with self.box.busy_here():
        for args in (("--", "./gradlew", "test", "--tests", "A"), ("--here", "--", "./gradlew", "build")):
            with self.subTest(args=args): self.assertIn("running here", self.box.run(*args).stderr)
        self.unlist_repository(); self.assertIn("not in the config", self.box.run(*BUILD).stderr)

def test_free_slot_is_not_enough_when_the_config_says_so(self):
    for local in ({"keep_first": False}, {"max_load": 0}):
        with self.subTest(local=local):
            self.box.config(local=local); self.assertIn('running on "laptop"', self.box.run(*BUILD).stderr)

def test_every_refusal_is_named_and_the_run_goes_on_here(self):
    self.box.config(repo={"before": ["false"]}, machines=[{"name": "far", "ssh": "unreachable.example"}, {"name": "hot", "max_load": 0}, {"name": "odd"}])
    with self.box.busy_here(): r = self.box.run(*BUILD)
    self.assertEqual((r.returncode, len(self.box.calls())), (0, 1))
    for text in ("far: ", "hot: load", '"odd" did not start: before', "running here"): self.assertIn(text, r.stderr)

def test_on(self):
    self.assertIn('running on "laptop"', self.box.run("--on", "laptop", *BUILD).stderr)
    self.box.config(machine={"max_load": 0})
    self.assertEqual((self.box.run("--on", "laptop", *BUILD).returncode, self.box.run("--on", "nobody", *BUILD).returncode), (75, 2))

def test_nothing_runs_twice_after_a_lost_connection(self):
    self.box.write("slow", "60")
    with self.box.busy_here(): p = self.box.start(*BUILD); self.box.wait_for(self.box.started); self.box.cut(); p.wait(15)
    self.assertEqual((p.returncode, len(self.box.calls())), (75, 1))

def test_second_session_in_the_same_worktree_stays(self):
    self.box.write("slow", "3")
    with self.box.busy_here():
        first = self.box.start(*BUILD); self.box.wait_for(self.box.started); second = self.box.run(*BUILD); first.wait(15)
    self.assertIn("worktree", second.stderr); self.assertIn("running here", second.stderr)

def test_fresh_starts_from_an_empty_folder(self):
    self.box.run("--on", "laptop", *BUILD); (self.box.tree() / "build/cache").touch()
    self.box.run("--on", "laptop", "--fresh", *BUILD); self.assertFalse((self.box.tree() / "build/cache").exists())

def test_explain_runs_nothing(self):
    with self.box.busy_here(): r = self.box.run("--explain", *BUILD)
    self.assertEqual((r.returncode, self.box.calls()), (0, [])); self.assertIn('would run on "laptop"', r.stderr)

def test_journal_keeps_tasks_but_no_values(self):
    self.box.run("--on", "laptop", *BUILD, "-Psecret=hunter2")
    text = self.journal.read_text(); record = json.loads(text)
    self.assertEqual((record["tasks"], record["where"], record["code"], self.journal.stat().st_mode & 0o777), (["build"], "laptop", 0, 0o600)); self.assertNotIn("hunter2", text)
    self.assertIn("build", self.box.run("status").stdout)
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_flow.py'`. Expected: `FAILED`, первый — `test_first_stays_and_second_leaves`.
- [ ] **Step 3: Реализовать порядок из раздела дизайна «Где выполнять»**
  - Место занимается попыткой взять блокировку, а не проверкой: два одновременных запуска не останутся оба.
  - Снимок делается один раз, когда нашлась подходящая машина, и служит всем следующим. `Unsupported` — здесь, с причиной; при `--on` — 75.
  - Неизвестное имя в `--on` — код 2. `--on` внутри `exclusive` действует, остальные вызовы там остаются здесь.
  - Перед переносом печатается `sending the tree to "laptop": ПРИЧИНА (load 0.2 of 12, 42 GiB memory free)`.
- [ ] **Step 4: Реализовать журнал:** только тяжёлые прогоны, файл 0600, после 1 МиБ переименовывается в `remote-run.jsonl.1`. `slot` — было ли здесь занято: по нему видно, сколько прогонов ещё накладывается. `status` показывает последние 5.
- [ ] **Step 5: Убедиться, что проходят**, и **Commit** — `feat(remote-run): pick the first machine that fits`.

### Task 10: Хук Claude Code

**Files:**
- Create: `remote_run/hook.py`, `claude-hooks/hooks.json`
- Modify: `.claude-plugin/plugin.json` (`"hooks": "./claude-hooks/hooks.json"`), `remote_run/cli.py`, `tests/test_plugin_structure.py`
- Test: `tests/test_remote_run_hook.py`

**Interfaces:**
- Consumes: `load`, `find`, `resolve`, `classify`.
- Produces: `parse(command: str) -> SimpleCall | None`, где `SimpleCall(directory: str | None, argv: tuple[str, ...])`; `run(stdin: TextIO, stderr: TextIO) -> int`.

- [ ] **Step 1: Написать тесты.** `hook(command)` передаёт JSON с `cwd` и `tool_input.command` в `remote-run hook`.

```python
STOPPED = ["./gradlew build", "cd app && ../gradlew build --console=plain", "export JAVA_HOME=/x && ./gradlew check 2>&1 | tail -50", "JAVA_HOME=/x timeout 1800 nice -n 10 ./gradlew test > out.log 2>&1",
    'date -Is && ./gradlew build; echo "exit $?"', "cargo test --workspace"]
PASSED = ["./gradlew test --tests A", "remote-run -- ./gradlew build", "remote-run --here -- ./gradlew build", "herdr-review exclusive -- ./gradlew build", "./gradlew build && ./gradlew check",
    "for i in 1 2; do ./gradlew build; done", "if true; then ./gradlew build; fi", "sh -c './gradlew build'", "echo './gradlew build'", "cat <<EOF\n./gradlew build\nEOF", "(cd app && ../gradlew build)",
    "./gradlew build &", "./gradlew $TASKS build", "cd $DIR && ./gradlew build", "ssh host ./gradlew build", "git commit -m 'run ./gradlew build'"]

def test_tables(self):
    for commands, code in ((STOPPED, 2), (PASSED, 0)):
        for command in commands:
            with self.subTest(command=command): self.assertEqual(self.hook(command).returncode, code)

def test_hint_says_where_to_put_it(self):
    self.assertIn('Insert "remote-run -- " right before the build command and repeat everything else unchanged', self.hook("./gradlew build").stderr)

def test_failure_of_the_hook_lets_the_command_through(self):
    self.assertEqual(self.box.run("hook", stdin="not json").returncode, 1)

def test_command_from_hooks_json(self):      # run through sh with CLAUDE_PLUGIN_ROOT set
    self.assertEqual(self.registered("./gradlew build").returncode, 2)
    self.box.config_path.unlink()
    r = self.registered("./gradlew build"); self.assertEqual((r.returncode, r.stderr), (0, ""))
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_remote_run_hook.py'`. Expected: `No module named 'remote_run.hook'`.
- [ ] **Step 3: Реализовать `parse`** на `shlex` с разделением знаков препинания. Допустимы простые команды через `&&`, `||`, `;`, `|` и перевод строки. Подоболочка, `&`, heredoc, ключевые слова оболочки, `sh -c`, `ssh`, `eval`, `xargs`, `flock` — `None`. Вызов `gradlew`, `gradle` или `cargo` должен быть ровно один и без `$` и обратных кавычек в аргументах. Каталог — последний `cd` с буквальным путём.
- [ ] **Step 4: Записать `claude-hooks/hooks.json`:** `PreToolUse`, matcher `Bash`, timeout 10, команда ниже. Без конфига Python даже не запускается.

```sh
[ -f "$HOME/.config/build-forge/remote.toml" ] || exit 0; exec "${CLAUDE_PLUGIN_ROOT}/bin/remote-run" hook
```

- [ ] **Step 5: В `test_plugin_structure.py`** проверить поле `hooks`, наличие файла и отсутствие каталога `hooks/` в корне.
- [ ] **Step 6: Убедиться, что проходят**, вместе с `claude plugin validate` и `agy plugin validate --strict` из того же набора, и **Commit** — `feat(remote-run): point direct heavy builds to remote-run`.

### Task 11: Протокол, скилл и README

**Files:**
- Modify: `skills/build/references/build-runner.md`, `claude-agents/build-runner.md`, `skills/build/SKILL.md`, `README.md`, `CHANGELOG.md`
- Test: `tests/test_plugin_structure.py`

- [ ] **Step 1: Написать тесты.** В `EXPECTED_BUILD_RUNNER_TOOLS` после `Bash(rustc:*)` добавить `Bash(remote-run:*)`. Новые утверждения:

```python
for marker in ("remote-run: exit", 'remote-run: running on "', "Exit code 75", "at least every 5 minutes"): self.assertIn(marker, protocol)
self.assertIn('remote-run: running on "', skill); self.assertIn("never run the Daemon Recovery Procedure for it", skill)
for marker in ("Bash(remote-run:*)", '"autoMode"', "remote.example.toml", "remote-run status"): self.assertIn(marker, readme)
```

- [ ] **Step 2: Убедиться, что падают.** Run: `python3 -m unittest discover -s tests -p 'test_plugin_structure.py'`. Expected: `FAILED`.
- [ ] **Step 3: Вставить в оба файла протокола** после `### Common Rules`, а в `tools:` агента — новую запись

```markdown
### Commands Run Through `remote-run`

`remote-run -- <build command>` runs a heavy Gradle or Cargo command on whichever of the user's machines has room for it. Its own lines start with `remote-run:`. These rules apply only to commands started through it and take precedence over the other execution rules.

1. **Switch to it when a hook asks.** If a hook rejects your build command and names `remote-run`, run the same command again with `remote-run -- ` inserted right before the build tool, for example `export JAVA_HOME="<dir>" && remote-run -- ./gradlew build --console=plain`. If the shell cannot find `remote-run`, run the command without it.
2. **The run ends with the line `remote-run: exit <code>`.** `BUILD SUCCESSFUL` appears earlier, before the reports are in place. In a waiting loop use the marker `remote-run: exit`.
3. **The ~20-minute budget does not apply.** Another machine can take longer. Keep waiting while the output grows: `remote-run` adds a line at least every 5 minutes. After ~10 minutes without growth, stop waiting and report INFRASTRUCTURE FAILURE with Cause `orphaned background build`.
4. **Exit code 75 means there is no result**, not that tests failed. Report INFRASTRUCTURE FAILURE with Cause `other environment issue`, the `remote-run:` lines in Details, and Recommended Action `safe to retry`.
5. **`remote-run: running on "<machine>"` means the build is not here.** Process IDs and lock owners in its output belong to that machine: never look them up with `ps`, `jps`, or `jstack`. Every INFRASTRUCTURE FAILURE of such a run gets Recommended Action `safe to retry`, never daemon recovery. After `remote-run: running here` all the usual rules apply.
6. **Pass on the warning** `remote-run: built files here are the old ones` in your report.
```

- [ ] **Step 4: Дополнить `SKILL.md`.** В Step 1: если правила проекта или хук называют `remote-run`, он остаётся в команде для исполнителя. В Step 2, пятым пунктом под INFRASTRUCTURE FAILURE:

```markdown
5. If the build ran on another machine (`remote-run: running on "<machine>"` in the report), never run the Daemon Recovery Procedure for it, even when the user says the build is stuck: `gradlew --stop` would abort the heavy run that stayed on this machine and leave the remote one alone. To stop a remote run, stop its `remote-run` command.
```

- [ ] **Step 5: README, раздел `### Heavy runs on another machine (optional)`:** что делает команда; требования обеих сторон; путь конфига, ссылка на пример, файл правит только пользователь; что отправляется (всё, кроме игнорируемых файлов вне индекса) и куда; `remote-run status` и `--explain`; как убрать всё с той машины (удалить `root`); настройки ниже. Число записей в списке инструментов — 44.

```json
{
  "permissions": { "allow": ["Bash(remote-run:*)"] },
  "autoMode": { "environment": ["$defaults", "laptop.example is my own machine. remote-run sends the working trees of the repositories listed in ~/.config/build-forge/remote.toml there to build and test them."] }
}
```

- [ ] **Step 6: CHANGELOG, `## [Unreleased]`:** Added — `remote-run` и хук; Changed — протокол и `tools:` с 44 entries.
- [ ] **Step 7: Убедиться, что весь набор проходит**, и **Commit** — `docs(remote-run): teach build-runner and the README about remote runs`.

### Task 12: Приёмка на настоящей машине

Номера — из раздела дизайна «Приёмка на настоящем ноутбуке». Личные адреса и числа остаются в отчёте пользователю, не в репозитории.

- [ ] **Step 1: Спросить пользователя** и с его согласия записать личный `remote.toml` и две настройки из README. Expected: `bin/remote-run status` показывает машину строкой `fits`.
- [ ] **Step 2 (№ 3): Машина недоступна.** Временный HOME, в конфиге адрес `192.0.2.1`, место здесь занято. Expected: `running here` не позже чем через 10 секунд.
- [ ] **Step 3 (№ 6): Идёт `herdr-review exclusive`.** Expected: тяжёлый прогон печатает `running on`.
- [ ] **Step 4 (№ 2): `cargo test --workspace` Rust-проекта** через `--on`. Expected: `exit 0`.
- [ ] **Step 5 (№ 1): Два полных прогона JVM-проекта** из разных worktree на одном коммите. Expected: первый здесь, второй там, число тестов в XML одинаковое.
- [ ] **Step 6 (№ 4): Посреди интеграционных тестов** отменить прогон, в другом — остановить `ssh` сигналом SIGSTOP. Expected: через две минуты там нет процессов прогона и его контейнеров (`docker ps`).
- [ ] **Step 7 (№ 5): Сессия агента с плагином из ветки** (`claude --plugin-dir`) выполняет `./gradlew build`. Expected: хук отклоняет вызов, агент сам повторяет его через `remote-run`.
- [ ] **Step 8: Исправить найденное**, сначала падающим тестом, и отчитаться по каждому номеру с числами.

После приёмки: ревью всей ветки, `git rm -r docs/superpowers`, отправка и PR — с согласия пользователя.
