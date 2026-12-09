"""garmin-weight 수집 워크플로(garmin_weight_sync.yml)의 셸 스텝 테스트.

2026-12-09에 zzskm.github.io의 tests/test_garmin_workflows.py에서 수집 부분을 옮겨 왔다(probe 부분은 그쪽에 남았다).
수집 코드와 그 테스트는 사이트 저장소에 있고, 여기서는 이 저장소의 워크플로 스텝만 본다.

워크플로 YAML에서 스텝 본문을 떼어 bash로 실제로 돌린다. 스텝 안의 `python`은 인자만 적는 셸 함수로 바꾼다.
테스트는 표준 라이브러리만 쓰므로 YAML은 파서 없이 들여쓰기로 읽는다.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SYNC_WORKFLOW = "garmin_weight_sync.yml"


def find_bash() -> str | None:
    candidates: list[str | None] = [shutil.which("bash")]
    if sys.platform == "win32":
        # PATH의 bash가 WSL 실행기(System32)일 수 있다. Git Bash를 먼저 찾는다.
        candidates = [r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe", *candidates]
    for candidate in candidates:
        if candidate and Path(candidate).exists() and "system32" not in candidate.lower():
            return candidate
    return None


BASH = find_bash()


def step_scripts(workflow: str) -> dict[str, str]:
    """{스텝 이름: `run: |` 본문}. 이름 없는 스텝과 `run: >-`처럼 접는 본문은 넣지 않는다."""
    lines = (WORKFLOWS / workflow).read_text(encoding="utf-8").splitlines()
    scripts: dict[str, str] = {}
    name: str | None = None
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith("- "):
            name = stripped[len("- name:"):].strip() if stripped.startswith("- name:") else None
        if stripped == "run: |" and name:
            key_indent = len(lines[index]) - len(lines[index].lstrip())
            body: list[str] = []
            index += 1
            while index < len(lines) and (not lines[index].strip() or len(lines[index]) - len(lines[index].lstrip()) > key_indent):
                body.append(lines[index])
                index += 1
            indent = min(len(line) - len(line.lstrip()) for line in body if line.strip())
            scripts[name] = "\n".join(line[indent:] for line in body).rstrip() + "\n"
            continue
        index += 1
    return scripts


def step_block(workflow: str, step_name: str) -> str:
    """이름으로 찾은 스텝의 YAML 원문(다음 스텝 전까지)."""
    lines = (WORKFLOWS / workflow).read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == f"- name: {step_name}")
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = [lines[start]]
    for line in lines[start + 1:]:
        if line.strip().startswith("- ") and len(line) - len(line.lstrip()) == indent:
            break
        block.append(line)
    return "\n".join(block)


def step_condition(workflow: str, step_name: str) -> str | None:
    for line in step_block(workflow, step_name).splitlines():
        if line.strip().startswith("if:"):
            return line.strip()[len("if:"):].strip()
    return None


def run_bash(script: str, env: dict[str, str] | None = None, *extra_args: str,
             cwd: Path | None = None) -> subprocess.CompletedProcess:
    assert BASH is not None
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "step.sh"
        path.write_text(script, encoding="utf-8", newline="\n")
        return subprocess.run([BASH, *extra_args, str(path)], env={**os.environ, **(env or {})}, cwd=cwd,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)


def posix(path: Path) -> str:
    """bash와 Windows용 openssl·git이 모두 읽는 경로(C:/…)."""
    return str(path).replace("\\", "/")


@unittest.skipUnless(BASH or os.environ.get("CI"), "bash not found")
class SyncStepInputTests(unittest.TestCase):
    """수동 실행 입력이 수집 스텝을 어떻게 지나가는지. 날 수 범위와 날짜의 뜻은 sync_garmin.py가 본다."""

    # 스텝의 python 호출을 인자만 한 줄씩 적는 함수로 바꾼다.
    STUB = "python() { printf 'ARG:%s\\n' \"$@\"; }\n"

    @classmethod
    def setUpClass(cls) -> None:
        if BASH is None:
            raise AssertionError("bash is required in CI")
        cls.script = cls.STUB + step_scripts(SYNC_WORKFLOW)["Sync Garmin aggregates"]

    def run_step(self, backfill_days: str, end_date: str = "") -> tuple[int, list[str], str]:
        done = run_bash(self.script, {"BACKFILL_DAYS": backfill_days, "END_DATE": end_date})
        output = done.stdout + done.stderr
        args = [line[len("ARG:"):] for line in done.stdout.splitlines() if line.startswith("ARG:")]
        return done.returncode, args, output

    def test_valid_inputs_reach_the_script_unchanged(self) -> None:
        script = "garmin-weight/scripts/sync_garmin.py"
        cases = {
            ("3", ""): [script, "--backfill-days", "3"],
            ("1", ""): [script, "--backfill-days", "1"],
            ("60", ""): [script, "--backfill-days", "60"],
            ("30", "2026-10-31"): [script, "--backfill-days", "30", "--date", "2026-10-31"],
            # 61~99와 실제로 없는 날짜·미래 날짜는 스크립트가 거절한다(tests/test_garmin_sync.py).
            ("99", "2026-02-31"): [script, "--backfill-days", "99", "--date", "2026-02-31"],
        }
        for (days, end), expected in cases.items():
            with self.subTest(days=days, end=end):
                code, args, output = self.run_step(days, end)
                self.assertEqual((0, expected), (code, args), output)

    def test_malformed_backfill_days_stop_the_step(self) -> None:
        # 08·09·018·099는 예전 스텝에서 8진수 오류로 검사가 통째로 빠져 보호 없이 스크립트에 넘어갔다.
        for days in ("08", "09", "018", "099", "030", "0", "00", "100", "", " ", "3 ", " 3", "-1", "+3", "1e1", "3.0",
                     "three", "3; echo pwned", "$(echo pwned)", "3\n4"):
            with self.subTest(days=days):
                code, args, output = self.run_step(days)
                self.assertEqual((1, []), (code, args), output)
                self.assertIn("::error::backfill_days must be a whole number from 1 to 60", output)
                self.assertNotIn("pwned", output)
                self.assertNotIn("value too great for base", output)

    def test_malformed_end_date_stops_the_step(self) -> None:
        for end in ("2026-1-5", "20261125", "2026/11/25", "tomorrow", "2026-11-25 ", "2026-11-25; echo pwned",
                    "$(echo pwned)", "2026-11-25\n2026-11-26"):
            with self.subTest(end=end):
                code, args, output = self.run_step("3", end)
                self.assertEqual((1, []), (code, args), output)
                self.assertIn("::error::end_date must be YYYY-MM-DD", output)
                self.assertNotIn("pwned", output)

    def test_step_leaves_the_checks_to_the_script(self) -> None:
        body = step_scripts(SYNC_WORKFLOW)["Sync Garmin aggregates"]
        # 셸 산술과 날짜 계산, 보호 여부 판단은 스크립트로 옮겼다. 되돌아오면 8진수 문제가 다시 생긴다.
        self.assertNotIn("((", body)
        self.assertNotIn("--protect-existing", body)
        self.assertNotIn("date +", body)


class SyncStepConditionTests(unittest.TestCase):
    """수집 워크플로의 스텝 조건(재검토 SY9, SY11). 러너에서는 main의 실행으로만 확인되므로 글자로 고정한다."""

    def test_commit_depends_on_the_sync_step_only(self) -> None:
        # success()로 걸면 수집 뒤의 뒷정리(토큰 암호화, 캐시 저장, 아티팩트)가 실패했을 때 받은 데이터가 버려진다.
        self.assertIn("id: sync", step_block(SYNC_WORKFLOW, "Sync Garmin aggregates"))
        condition = step_condition(SYNC_WORKFLOW, "Commit and push data") or ""
        self.assertIn("steps.sync.outcome == 'success'", condition)
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        self.assertIn("!cancelled()", condition)
        self.assertNotIn("success()", condition)

    def test_token_cache_is_restored_and_saved_on_main_only(self) -> None:
        # 다른 브랜치의 수동 실행이 main의 토큰으로 로그인하면 갱신된 토큰이 저장되지 않아 main의 캐시가 무효가 된다.
        self.assertEqual("github.ref == 'refs/heads/main'", step_condition(SYNC_WORKFLOW, "Restore token cache"))
        self.assertIn("github.ref == 'refs/heads/main'", step_condition(SYNC_WORKFLOW, "Encrypt tokens for the cache") or "")
        self.assertIn("steps.token-encrypt.outputs.save == 'true'", step_condition(SYNC_WORKFLOW, "Save token cache") or "")

    def test_cleanup_steps_run_after_a_failed_sync(self) -> None:
        for name in ("Encrypt tokens for the cache", "Save token cache", "Remove plaintext tokens", "Upload artifacts"):
            with self.subTest(step=name):
                self.assertIn("always()", step_condition(SYNC_WORKFLOW, name) or "")



@unittest.skipUnless(BASH or os.environ.get("CI"), "bash not found")
class StepSyntaxTests(unittest.TestCase):
    def test_every_multiline_step_parses(self) -> None:
        for workflow in (SYNC_WORKFLOW,):
            scripts = step_scripts(workflow)
            self.assertTrue(scripts, workflow)
            for name, script in scripts.items():
                with self.subTest(workflow=workflow, step=name):
                    self.assertNotIn("${{", script, "expressions belong in env:, not in the script")
                    done = run_bash(script, None, "-n")
                    self.assertEqual(0, done.returncode, done.stderr)

    def test_expected_steps_are_found(self) -> None:
        self.assertLessEqual({"Bring previous data", "Sync Garmin aggregates", "Decrypt token cache",
                              "Encrypt tokens for the cache", "Commit and push data", "Check auth secrets"},
                             set(step_scripts(SYNC_WORKFLOW)))

    def test_code_comes_from_the_site_and_results_go_to_the_data_branch(self) -> None:
        checkout = step_block(SYNC_WORKFLOW, "Checkout site code")
        self.assertIn("repository: zzskm/zzskm.github.io", checkout)
        self.assertIn("ref: main", checkout)
        self.assertIn("persist-credentials: false", checkout)
        self.assertIn("ref: data", step_block(SYNC_WORKFLOW, "Checkout data branch"))
        self.assertIn("working-directory: site", step_block(SYNC_WORKFLOW, "Sync Garmin aggregates"))
        commit = step_block(SYNC_WORKFLOW, "Commit and push data")
        self.assertIn("working-directory: data-repo", commit)
        self.assertIn("DATA_BRANCH: data", commit)


@unittest.skipUnless(BASH or os.environ.get("CI"), "bash not found")
class TokenStepTests(unittest.TestCase):
    """토큰 캐시 스텝(재검토 TD1). 암호화와 복호화가 서로 맞는지, 키가 없거나 틀릴 때, 토큰이 그대로일 때를 본다.

    스텝 본문을 그대로 돌린다. 로컬(Git Bash)에 jq가 없으면 같은 검사를 하는 셸 함수로 대신한다. CI는 실제 jq를 쓴다.
    """

    JQ_STUB = (
        "command -v jq >/dev/null 2>&1 || "
        "jq() { grep -q '\"di_token\"' \"$3\" && grep -q '\"di_refresh_token\"' \"$3\"; }\n"
    )
    TOKENS = '{"di_token": "access-1", "di_refresh_token": "refresh-1", "di_client_id": "client"}\n'
    STEPS = ((SYNC_WORKFLOW, "Encrypt tokens for the cache"),)

    def run_step(self, workflow: str, name: str, runner_temp: Path, **env: str) -> subprocess.CompletedProcess:
        script = self.JQ_STUB + step_scripts(workflow)[name]
        return run_bash(script, {"RUNNER_TEMP": posix(runner_temp), "GITHUB_ENV": posix(runner_temp / "github_env"),
                                 "GITHUB_OUTPUT": posix(runner_temp / "github_output"), "BAD_KEY": "false", **env})

    @staticmethod
    def read(path: Path) -> str:
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def encrypt(self, workflow: str, step: str, runner_temp: Path, key: str = "key-1") -> subprocess.CompletedProcess:
        return self.run_step(workflow, step, runner_temp, GARMIN_TOKEN_KEY=key,
                             GARMIN_TOKEN_DIR=posix(runner_temp / "garmin-tokens"))

    def test_saved_tokens_come_back_on_the_next_run(self) -> None:
        for workflow, encrypt_step in self.STEPS:
            with self.subTest(workflow=workflow), tempfile.TemporaryDirectory() as tmp:
                first, second = Path(tmp) / "run1", Path(tmp) / "run2"
                (first / "garmin-tokens").mkdir(parents=True)
                second.mkdir()
                (first / "garmin-tokens" / "garmin_tokens.json").write_text(self.TOKENS, encoding="utf-8", newline="\n")

                done = self.encrypt(workflow, encrypt_step, first)
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                encrypted = first / "garmin-token-cache" / "garmin_tokens.json.enc"
                self.assertTrue(encrypted.is_file())
                self.assertNotIn(b"refresh-1", encrypted.read_bytes())
                self.assertIn("save=true", self.read(first / "github_output"))

                # 다음 실행의 러너에는 캐시만 있다.
                shutil.copytree(first / "garmin-token-cache", second / "garmin-token-cache")
                done = self.run_step(workflow, "Decrypt token cache", second, GARMIN_TOKEN_KEY="key-1")
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                restored = second / "garmin-tokens" / "garmin_tokens.json"
                self.assertEqual(self.TOKENS, self.read(restored))
                self.assertEqual(f"GARMIN_TOKEN_DIR={posix(second)}/garmin-tokens\n", self.read(second / "github_env"))

                # 토큰이 그대로면 다시 저장하지 않는다. 바뀌었으면 저장한다.
                done = self.encrypt(workflow, encrypt_step, second)
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertNotIn("save=true", self.read(second / "github_output"))
                restored.write_text(self.TOKENS.replace("access-1", "access-2"), encoding="utf-8", newline="\n")
                done = self.encrypt(workflow, encrypt_step, second)
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertIn("save=true", self.read(second / "github_output"))

    def test_a_wrong_key_falls_back_without_a_token_file(self) -> None:
        for workflow, encrypt_step in self.STEPS:
            with self.subTest(workflow=workflow), tempfile.TemporaryDirectory() as tmp:
                first, second = Path(tmp) / "run1", Path(tmp) / "run2"
                (first / "garmin-tokens").mkdir(parents=True)
                second.mkdir()
                (first / "garmin-tokens" / "garmin_tokens.json").write_text(self.TOKENS, encoding="utf-8", newline="\n")
                self.assertEqual(0, self.encrypt(workflow, encrypt_step, first).returncode)
                shutil.copytree(first / "garmin-token-cache", second / "garmin-token-cache")

                done = self.run_step(workflow, "Decrypt token cache", second, GARMIN_TOKEN_KEY="another-key")
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                restored = second / "garmin-tokens" / "garmin_tokens.json"
                # 틀린 키는 거의 항상 복호화 오류다. 256번에 한 번쯤은 채움 검사를 지나 쓰레기 값이 나온다.
                # 어느 쪽이든 평문 토큰이 복원되면 안 된다.
                self.assertNotEqual(self.TOKENS, self.read(restored))
                if not restored.exists():
                    self.assertIn("::warning::garmin token cache could not be decrypted; using password", done.stdout)
                # 로그인은 비밀번호로 하고, 새 토큰은 이 디렉터리에 쓴다.
                self.assertIn("GARMIN_TOKEN_DIR=", self.read(second / "github_env"))


    def test_without_a_key_or_a_cache_the_step_does_nothing(self) -> None:
        for workflow, _ in self.STEPS:
            with self.subTest(workflow=workflow), tempfile.TemporaryDirectory() as tmp:
                runner_temp = Path(tmp)
                done = self.run_step(workflow, "Decrypt token cache", runner_temp, GARMIN_TOKEN_KEY="")
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertEqual("", self.read(runner_temp / "github_env"))
                self.assertFalse((runner_temp / "garmin-tokens").exists())
                # 키는 있지만 캐시가 아직 없다(첫 실행): 토큰 디렉터리만 정해 둔다.
                done = self.run_step(workflow, "Decrypt token cache", runner_temp, GARMIN_TOKEN_KEY="key-1")
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertIn("GARMIN_TOKEN_DIR=", self.read(runner_temp / "github_env"))
                self.assertFalse((runner_temp / "garmin-tokens" / "garmin_tokens.json").exists())

    def test_incomplete_tokens_are_not_saved(self) -> None:
        for workflow, encrypt_step in self.STEPS:
            with self.subTest(workflow=workflow), tempfile.TemporaryDirectory() as tmp:
                runner_temp = Path(tmp)
                (runner_temp / "garmin-tokens").mkdir()
                # 로그인 도중에 끊겨 리프레시 토큰이 없는 파일, 그리고 파일이 아예 없는 경우.
                for content in ('{"di_token": "access-1"}\n', None):
                    target = runner_temp / "garmin-tokens" / "garmin_tokens.json"
                    if content is None:
                        target.unlink()
                    else:
                        target.write_text(content, encoding="utf-8", newline="\n")
                    done = self.encrypt(workflow, encrypt_step, runner_temp)
                    self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                    self.assertFalse((runner_temp / "garmin-token-cache").exists())
                    self.assertNotIn("save=true", self.read(runner_temp / "github_output"))


@unittest.skipUnless(BASH or os.environ.get("CI"), "bash not found")
class BringPreviousDataTests(unittest.TestCase):
    """직전 결과를 data 브랜치 체크아웃에서 사이트 체크아웃의 기본 경로로 가져오는 스텝."""

    NAMES = "daily_metrics.enc.json daily_metrics.csv summary.json private.enc.json"

    def run_step(self, root: Path) -> subprocess.CompletedProcess:
        # 스텝 끝의 git rev-parse는 사이트 커밋을 알리는 용도다. 여기서는 사이트 체크아웃이 git 저장소가 아니므로 바꾼다.
        script = "git() { echo 0123456789ab; }\n" + step_scripts(SYNC_WORKFLOW)["Bring previous data"]
        return run_bash(script, {"DATA_FILES": self.NAMES}, cwd=root)

    def test_data_branch_files_win_and_site_files_fill_the_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data-repo" / "garmin-weight" / "data"
            site = root / "site" / "garmin-weight" / "data"
            data.mkdir(parents=True)
            site.mkdir(parents=True)
            (data / "summary.json").write_text("from data\n", encoding="utf-8")
            (site / "summary.json").write_text("from site\n", encoding="utf-8")
            (site / "daily_metrics.enc.json").write_text("site only\n", encoding="utf-8")
            done = self.run_step(root)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertEqual("from data\n", (site / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual("site only\n", (site / "daily_metrics.enc.json").read_text(encoding="utf-8"))
            self.assertFalse((site / "private.enc.json").exists())
            self.assertIn("previous summary.json from data", done.stdout)
            self.assertIn("previous daily_metrics.enc.json from site", done.stdout)
            self.assertIn("::notice::garmin site code 0123456789ab", done.stdout)

    def test_first_run_without_any_data_creates_the_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data-repo").mkdir()
            (root / "site").mkdir()
            done = self.run_step(root)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertTrue((root / "site" / "garmin-weight" / "data").is_dir())


@unittest.skipUnless((BASH and shutil.which("git")) or os.environ.get("CI"), "bash and git are required")
class CommitStepTests(unittest.TestCase):
    """데이터 커밋 스텝. 임시 저장소(원격, data 브랜치 작업 폴더)와 결과 폴더(사이트 체크아웃 흉내)로 스텝 본문을 그대로 돌린다."""

    FILES = ("garmin-weight/data/daily_metrics.csv", "garmin-weight/data/summary.json")
    BRANCH = "data"
    # 사용자의 git 설정(서명, 훅 등)이 섞이지 않게 한다.
    GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    # 테스트가 저장소를 준비할 때만 쓰는 이름. 스텝에는 넘기지 않는다(스텝은 git config로 봇의 이름을 정한다).
    IDENTITY = {"GIT_AUTHOR_NAME": "tester", "GIT_AUTHOR_EMAIL": "tester@example.invalid",
                "GIT_COMMITTER_NAME": "tester", "GIT_COMMITTER_EMAIL": "tester@example.invalid"}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin = self.tmp / "origin.git"
        self.git(self.tmp, "init", "-q", "--bare", "-b", self.BRANCH, str(self.origin))
        seed = self.clone("seed", fresh=True)
        # data 브랜치에는 버스 자료가 먼저 있다. 첫 실행 전에는 garmin-weight/가 없다.
        (seed / "bus-arrival").mkdir()
        (seed / "bus-arrival" / "status.json").write_text("bus v1\n", encoding="utf-8")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-q", "-m", "seed")
        self.git(seed, "push", "-q", "origin", f"HEAD:{self.BRANCH}")
        self.work = self.clone("data-repo")
        self.source = self.tmp / "site"
        self.script = "sleep() { :; }\n" + step_scripts(SYNC_WORKFLOW)["Commit and push data"]

    def git(self, cwd: Path, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **self.GIT_ENV, **self.IDENTITY}, capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
        self.assertEqual(0, done.returncode, f"git {' '.join(args)}: {done.stderr}")
        return done.stdout.strip()

    def clone(self, name: str, fresh: bool = False) -> Path:
        target = self.tmp / name
        if fresh:
            self.git(self.tmp, "init", "-q", "-b", self.BRANCH, str(target))
            self.git(target, "remote", "add", "origin", posix(self.origin))
        else:
            self.git(self.tmp, "clone", "-q", "-b", self.BRANCH, posix(self.origin), str(target))
        return target

    def write_data(self, root: Path, marker: str, files: tuple[str, ...] | None = None) -> None:
        for name in files or self.FILES:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{marker} {Path(name).name}\n", encoding="utf-8", newline="\n")

    def run_step(self, attempts: str = "5", files: tuple[str, ...] | None = None) -> subprocess.CompletedProcess:
        runner_temp = self.tmp / "runner"
        runner_temp.mkdir(exist_ok=True)
        return run_bash(self.script, {**self.GIT_ENV, "RUNNER_TEMP": posix(runner_temp), "DATA_FILES": " ".join(files or self.FILES),
                                      "SOURCE_DIR": posix(self.source), "DATA_BRANCH": self.BRANCH,
                                      "MAX_ATTEMPTS": attempts}, cwd=self.work)

    def origin_file(self, name: str) -> str:
        return self.git(self.origin, "show", f"{self.BRANCH}:{name}")

    def test_first_run_adds_the_folder_next_to_the_bus_data(self) -> None:
        self.write_data(self.source, "v1")
        done = self.run_step()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("Push succeeded on attempt 1.", done.stdout)
        self.assertEqual("v1 summary.json", self.origin_file(self.FILES[1]))
        self.assertEqual("bus v1", self.origin_file("bus-arrival/status.json"))
        self.assertEqual("chore: update garmin weight data|github-actions[bot]",
                         self.git(self.origin, "log", "-1", "--format=%s|%an", self.BRANCH))
        self.assertEqual(sorted(self.FILES), sorted(self.git(self.origin, "show", "--name-only", "--format=", self.BRANCH).splitlines()))

    def test_nothing_to_commit(self) -> None:
        self.write_data(self.source, "v1")
        self.assertEqual(0, self.run_step().returncode)
        self.git(self.work, "pull", "-q", "origin", self.BRANCH)
        before = self.git(self.origin, "rev-parse", self.BRANCH)
        done = self.run_step()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("No data changes to commit.", done.stdout)
        self.assertEqual(before, self.git(self.origin, "rev-parse", self.BRANCH))

    def test_push_is_retried_on_top_of_a_data_branch_that_moved(self) -> None:
        # 수집하는 사이에 버스 봇이 data에 푸시했다(squash로 이력이 바뀐 경우도 같다). 같은 데이터 파일을 건드린 커밋도 있다.
        other = self.clone("other")
        (other / "bus-arrival" / "status.json").write_text("bus v2\n", encoding="utf-8")
        self.write_data(other, "stale")
        self.git(other, "add", "-A")
        self.git(other, "commit", "-q", "-m", "someone else")
        self.git(other, "push", "-q", "origin", f"HEAD:{self.BRANCH}")

        self.write_data(self.source, "v2")
        done = self.run_step()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("Push failed on attempt 1; re-applying data files on the latest data.", done.stdout)
        self.assertIn("Push succeeded on attempt 2.", done.stdout)
        # 남의 커밋은 그대로 있고, 데이터 파일은 방금 받은 것이다.
        self.assertEqual("bus v2", self.origin_file("bus-arrival/status.json"))
        self.assertEqual(["v2 daily_metrics.csv", "v2 summary.json"], [self.origin_file(name) for name in self.FILES])
        self.assertEqual(["chore: update garmin weight data", "someone else", "seed"],
                         self.git(self.origin, "log", "--format=%s", self.BRANCH).splitlines())

    def test_missing_private_log_is_skipped_and_a_new_one_is_committed(self) -> None:
        # 비공개 기록(private.enc.json)은 키가 없거나 메모가 없으면 생기지 않는다. 없는 파일 때문에 스텝이 실패하면 안 된다.
        private = "garmin-weight/data/private.enc.json"
        files = (*self.FILES, private)
        self.write_data(self.source, "v2")
        done = self.run_step(files=files)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(sorted(self.FILES), sorted(self.git(self.origin, "show", "--name-only", "--format=", self.BRANCH).splitlines()))
        (self.source / private).write_text("{}\n", encoding="utf-8", newline="\n")
        done = self.run_step(files=files)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual("{}", self.origin_file(private))

    def test_gives_up_after_the_last_attempt(self) -> None:
        hook = self.origin / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        before = self.git(self.origin, "rev-parse", self.BRANCH)
        self.write_data(self.source, "v2")
        done = self.run_step(attempts="2")
        self.assertEqual(1, done.returncode, done.stdout + done.stderr)
        self.assertIn("Push failed on attempt 2", done.stdout)
        self.assertIn("::error::Push still failing after 2 attempts", done.stdout)
        self.assertEqual(before, self.git(self.origin, "rev-parse", self.BRANCH))


if __name__ == "__main__":
    unittest.main()
