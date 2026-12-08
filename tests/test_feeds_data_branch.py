"""data 브랜치 분리 구조(BUS_DATA_REPO)의 게시·행수 가드·검증 테스트."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "bus-arrival" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


guard_rows = _load("feeds_guard_rows", "guard_rows.py")
prepare_publish = _load("feeds_prepare_publish", "prepare_publish.py")
verify_runtime = _load("feeds_verify_runtime", "verify_runtime.py")


class DataBranchSeparationTests(unittest.TestCase):
    GIT_ENV = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.invalid",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.invalid",
    }

    def _git(self, cwd: Path, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **self.GIT_ENV},
                              capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(0, done.returncode, f"git {' '.join(args)}: {done.stderr}")
        return done.stdout.strip()

    def test_prepare_publish_and_guard_rows_work_against_separate_data_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_repo = Path(tmp) / "data-repo"
            bus_dir = data_repo / "bus-arrival"
            bus_dir.mkdir(parents=True)
            self._git(data_repo, "init", "-q", "-b", "data")

            today = dt.datetime.now(dt.timezone.utc).astimezone(dt.timezone(dt.timedelta(hours=9))).date().isoformat()
            csv_text = f"ts_kst,vehId,predict_sec\n{today}T18:00:00+09:00,11,600\n{today}T18:01:00+09:00,11,540\n"
            (bus_dir / "predict_log.csv").write_text(csv_text, encoding="utf-8")
            (bus_dir / "arrival_log.csv").write_text("ts_kst,vehId,est_arrival_ts\n", encoding="utf-8")
            (bus_dir / "status.json").write_text(json.dumps({
                "runtime_schema_version": 2,
                "last_poll": f"{today}T18:01:00+09:00",
                "api_response_received_at": f"{today}T18:01:00+09:00",
                "model_status": "unavailable",
            }), encoding="utf-8")
            (bus_dir / "summary.json").write_text(json.dumps({
                "runtime_schema_version": 2,
                "generated_at": f"{today}T18:01:00+09:00",
                "safety_model": {"version": 2, "model_status": "unavailable"},
            }), encoding="utf-8")
            self._git(data_repo, "add", "-A")
            self._git(data_repo, "commit", "-q", "-m", "seed data")

            # prepare_publish accepts an explicit path in data-repo.
            done = subprocess.run([sys.executable, str(SCRIPTS / "prepare_publish.py"), str(bus_dir / "status.json")],
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(0, done.returncode, done.stderr)
            status = json.loads((bus_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual("prepared_not_deployed", status["publication_stage"])

            # verify_runtime passes against data-repo/bus-arrival.
            done_v = subprocess.run([sys.executable, str(SCRIPTS / "verify_runtime.py"), "--base", str(bus_dir)],
                                    capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(0, done_v.returncode, done_v.stdout + done_v.stderr)

            # guard_rows passes when row count does not shrink, and fails if a row is dropped.
            self.assertEqual(0, guard_rows.main(["--repo", str(data_repo), "bus-arrival"]))
            (bus_dir / "predict_log.csv").write_text(f"ts_kst,vehId,predict_sec\n{today}T18:00:00+09:00,11,600\n",
                                                     encoding="utf-8")
            self.assertEqual(1, guard_rows.main(["--repo", str(data_repo), "bus-arrival"]))


@unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "bash and git are required")
class DataSquashTests(unittest.TestCase):
    """squash_data.sh: data 이력을 최신 트리 하나로 줄이고, 그 사이 들어온 푸시는 지우지 않는다."""

    GIT_ENV = DataBranchSeparationTests.GIT_ENV
    SCRIPT = SCRIPTS / "squash_data.sh"

    def _run(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        done = subprocess.run(list(args), cwd=cwd, env={**os.environ, **self.GIT_ENV},
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        if check:
            self.assertEqual(0, done.returncode, f"{' '.join(args)}: {done.stdout}{done.stderr}")
        return done

    def _git(self, cwd: Path, *args: str) -> str:
        return self._run(cwd, "git", *args).stdout.strip()

    def _origin_with_history(self, base: Path, commits: int) -> Path:
        origin = base / "origin.git"
        self._git(base, "init", "-q", "--bare", "-b", "data", str(origin))
        seed = base / "seed"
        self._git(base, "init", "-q", "-b", "data", str(seed))
        for n in range(commits):
            (seed / "bus-arrival").mkdir(exist_ok=True)
            (seed / "bus-arrival" / "status.json").write_text(json.dumps({"poll": n}), encoding="utf-8")
            (seed / "bus-arrival" / "predict_log.csv").write_text("ts\n" + "".join(f"{i}\n" for i in range(n + 1)),
                                                                  encoding="utf-8")
            self._git(seed, "add", "-A")
            self._git(seed, "commit", "-q", "-m", f"bus: {n}")
        self._git(seed, "push", "-q", str(origin), "data")
        return origin

    def _clone(self, origin: Path, target: Path, depth: int = 2) -> Path:
        self._git(origin.parent, "clone", "-q", "--branch", "data", f"--depth={depth}",
                  f"file://{origin.as_posix()}", str(target))
        return target

    def test_squash_keeps_the_tree_and_leaves_one_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            origin = self._origin_with_history(base, 5)
            tree_before = self._git(origin, "rev-parse", "data^{tree}")
            work = self._clone(origin, base / "work")
            done = self._run(work, "bash", str(self.SCRIPT), ".")
            self.assertIn("squashed to one commit", done.stdout)
            self.assertEqual(tree_before, self._git(origin, "rev-parse", "data^{tree}"))
            self.assertEqual("1", self._git(origin, "rev-list", "--count", "data"))
            # 두 번째 실행은 이미 한 커밋이라 아무것도 하지 않는다.
            again = self._clone(origin, base / "again")
            done = self._run(again, "bash", str(self.SCRIPT), ".")
            self.assertIn("already has a single commit", done.stdout)
            self.assertEqual("1", self._git(origin, "rev-list", "--count", "data"))

    def test_squash_refuses_when_data_moved_after_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            origin = self._origin_with_history(base, 3)
            work = self._clone(origin, base / "work")
            # 체크아웃 뒤에 수집 세션이 새 데이터를 푸시했다.
            other = self._clone(origin, base / "other", depth=1)
            (other / "bus-arrival" / "status.json").write_text(json.dumps({"poll": "new"}), encoding="utf-8")
            self._git(other, "commit", "-q", "-am", "bus: new")
            self._git(other, "push", "-q", "origin", "data")
            tip = self._git(origin, "rev-parse", "data")
            done = self._run(work, "bash", str(self.SCRIPT), ".", check=False)
            self.assertNotEqual(0, done.returncode)
            self.assertEqual(tip, self._git(origin, "rev-parse", "data"))


if __name__ == "__main__":
    unittest.main()
