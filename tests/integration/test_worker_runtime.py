# tests/integration/test_worker_runtime.py
"""Реальный worker и адресный healthcheck в изолированной сети одноразового RabbitMQ."""

import json
import shutil
import subprocess
import time
from uuid import uuid4

import pytest

from app.settings import ROOT

pytestmark = pytest.mark.external


def test_worker_becomes_healthy_and_processes_background_comparison(tmp_path):
    """Проверяет pong и настоящий PDF-use-case без доступа к общему брокеру или GPU."""
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("Нужен Docker CLI")

    def call(*args, timeout=25):
        """Ограничивает ожидание Docker; тестовые пароли не относятся к секретам окружения."""
        return subprocess.run(
            [docker, *args], capture_output=True, text=True, encoding="utf-8", timeout=timeout
        )

    for image in ("contract-diff-search-tests", "rabbitmq:4.1-management"):
        if call("image", "inspect", image).returncode:
            pytest.skip(f"Сначала соберите/загрузите тестовый образ {image}")
    name = "contract-diff-smoke-" + uuid4().hex[:10]
    broker, worker = name + "-rabbit", name + "-worker"
    environment = tmp_path / "test.env"
    environment.write_text(
        "RABBITMQ_HOST=127.0.0.1\nRABBITMQ_USER=guest\nRABBITMQ_PASSWORD=guest\nRABBITMQ_VHOST=/\nNATIVE_THREADS=1\n",
        encoding="utf-8",
    )
    data = tmp_path / "data"
    data.mkdir()
    producer = tmp_path / "producer.py"
    producer.write_text(
        '"""Создаёт и ожидает синтетическое фоновое сравнение в тестовом контейнере."""\n'
        "import io, json, time\n"
        "from pathlib import Path\n"
        "from app.settings import Settings\nfrom app.bootstrap import build_service\n"
        "from tests.factories import pdf\n"
        "service=build_service(Settings())\n"
        "a=pdf(Path('/tmp/old.pdf'), ['2.2. Advance payment 70%.']).read_bytes()\n"
        "b=pdf(Path('/tmp/new.pdf'), ['2.2. Advance payment 50%.']).read_bytes()\n"
        "job=service.submit('synthetic-capability','old.pdf',io.BytesIO(a),'new.pdf',io.BytesIO(b),False)\n"
        "deadline=time.monotonic()+60\n"
        "while time.monotonic()<deadline:\n"
        " current=service.repository.get(job.id)\n"
        " if current.status in {'completed','completed_with_warnings','failed'}: break\n"
        " time.sleep(.2)\n"
        "assert current.status in {'completed','completed_with_warnings'}, current.status\n"
        "result=service.result(job.id,'synthetic-capability')\n"
        "assert any(d['old_text']=='70%' and d['new_text']=='50%' for d in result['differences'])\n"
        "print(json.dumps({'status':current.status,'differences':len(result['differences'])}))\n",
        encoding="utf-8",
    )
    try:
        started = call(
            "run",
            "-d",
            "--name",
            broker,
            "--hostname",
            broker,
            "--user",
            "999:999",
            "--network",
            "none",
            "--tmpfs",
            "/var/lib/rabbitmq:rw,uid=999,gid=999,mode=0700,size=128m",
            "--memory",
            "512m",
            "--cpus",
            "1",
            "--env",
            "RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS=+S 1:1",
            "--env",
            "RABBITMQ_CTL_ERL_ARGS=+S 1:1 +A 1",
            "rabbitmq:4.1-management",
        )
        assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            ready = call(
                "exec",
                broker,
                "timeout",
                "5s",
                "rabbitmq-diagnostics",
                "-q",
                "check_running",
                timeout=8,
            )
            if ready.returncode == 0:
                break
            time.sleep(0.5)
        else:
            state = call(
                "inspect",
                broker,
                "--format",
                "{{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}",
            )
            logs = call("logs", "--tail", "15", broker)
            pytest.fail(
                "Одноразовый брокер не запустился: "
                + state.stdout
                + logs.stdout[-1500:]
                + logs.stderr[-1500:]
            )
        mounts = []
        for source, target in (
            (ROOT / "app", "/srv/app/app"),
            (ROOT / "tests", "/srv/app/tests"),
            (producer, "/srv/app/producer.py"),
        ):
            mounts += ["--mount", f"type=bind,source={source},target={target},readonly"]
        started = call(
            "run",
            "--rm",
            "-d",
            "--name",
            worker,
            "--network",
            "container:" + broker,
            "--memory",
            "2g",
            "--cpus",
            "2",
            "--pids-limit",
            "256",
            "--tmpfs",
            "/tmp:rw,nosuid,size=512m",
            "--env-file",
            str(environment),
            "--mount",
            f"type=bind,source={data},target=/srv/app/.data",
            *mounts,
            "--health-cmd",
            "python -m app.worker_health",
            "--health-interval",
            "5s",
            "--health-timeout",
            "10s",
            "--health-start-period",
            "15s",
            "contract-diff-search-tests",
            "python",
            "-m",
            "app.worker",
        )
        assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = call("inspect", worker, "--format", "{{.State.Health.Status}}")
            if state.stdout.strip() == "healthy":
                break
            time.sleep(0.5)
        else:
            pytest.fail("Worker не стал healthy в изолированном runtime")
        produced = call("exec", worker, "python", "/srv/app/producer.py", timeout=90)
        assert produced.returncode == 0, produced.stderr[-2000:]
        report = json.loads(produced.stdout.strip().splitlines()[-1])
        assert report["differences"] >= 1
        assert call("exec", worker, "python", "-m", "app.worker_health").returncode == 0
        logs = call("logs", worker)
        assert "pthread_create failed" not in logs.stderr + logs.stdout
        events = [
            json.loads(line)
            for line in (logs.stdout + "\n" + logs.stderr).splitlines()
            if line.startswith("{")
        ]
        assert any(
            event.get("operation") == "comparison_process" and event.get("status") == "success"
            for event in events
        )
    finally:
        call("rm", "-f", worker, broker)


@pytest.mark.real
def test_excel_isolated_runtime():
    """Два параллельных задания через HTTP и реальный брокер в замкнутом сетевом пространстве."""
    import base64

    from scripts.check_excel_matrix import evaluate
    from tests.integration.test_excel import OUT, SAMPLES, project

    image = "contract-diff-runtime:excel"
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("Не установлен Docker CLI")

    def call(*args, body=None):
        """Пересылает только две книги в HTTP-клиент, не подключает каталоги проекта."""
        execution = subprocess.run([docker, *args], input=body, capture_output=True, timeout=160)
        if execution.returncode:
            pytest.fail(execution.stderr.decode("utf-8", "replace")[-1400:])
        return execution.stdout.decode("utf-8").strip()

    prefix = "xlsx-" + uuid4().hex[:12]
    broker, worker, api, volume = [
        prefix + "-" + name for name in ("broker", "worker", "api", "data")
    ]
    try:
        call(
            "run",
            "--name",
            broker,
            "-d",
            "--network",
            "none",
            "--memory",
            "512m",
            "-e",
            "RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS=+S 1:1",
            "rabbitmq:4.1-management",
        )
        call("volume", "create", volume)
        options = [
            "--network",
            "container:" + broker,
            "-v",
            volume + ":/srv/app/.data",
            "--memory",
            "3g",
            "--cpus",
            "2",
        ]
        for entry in (
            "RABBITMQ_HOST=127.0.0.1",
            "RABBITMQ_USER=guest",
            "RABBITMQ_PASSWORD=guest",
            "RABBITMQ_VHOST=/",
        ):
            options += ["-e", entry]
        call("run", "-d", "--name", api, *options, image)
        call("run", "-d", "--name", worker, *options, image, "python", "-m", "app.worker", "excel")
        call(
            "exec",
            worker,
            "python",
            "-c",
            "from pathlib import Path;assert all(not Path(n).exists() for n in ('examples','renders','tests','scripts','docs'));assert not list(Path('.').rglob('expected_matrix.json'))",
        )
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            ready = subprocess.run(
                [docker, "exec", worker, "python", "-m", "app.worker_health", "excel"],
                capture_output=True,
                timeout=15,
            )
            if not ready.returncode:
                break
            time.sleep(1)
        else:
            pytest.fail("Потребитель Excel не готов")
        body = json.dumps(
            [
                base64.b64encode((SAMPLES / n).read_bytes()).decode()
                for n in ("prev.xlsx", "after.xlsx")
            ]
        ).encode()
        # Отдельный клиент в пространстве loopback, без общих каталогов и сессий.
        code = """
import sys,json,time,httpx,base64,uuid,concurrent.futures
books=[base64.b64decode(v) for v in json.load(sys.stdin)]
def run(i):
    start=time.monotonic()
    client=httpx.Client(base_url='http://127.0.0.1:8082',timeout=90,headers={'X-Requested-With':'ContractDiff'})
    client.get('/').raise_for_status()
    files={key:(uuid.uuid4().hex+'.xlsx',data) for key,data in zip(['old','new'],books)}
    response=client.post('/api/v1/comparisons',files=files,data={'use_ai':'true'}).raise_for_status()
    job=response.json()
    assert not job['use_ai']
    url='/api/v1/comparisons/'+job['id']
    stages={}
    while time.monotonic()-start<100:
        current=client.get(url).raise_for_status().json()
        stages.setdefault(current['stage'],time.monotonic())
        if current['status']=='completed':break
        assert current['status'] in ['processing','queued'],current['status']
        time.sleep(.04)
    assert current['status']=='completed'
    elapsed=time.monotonic()-start
    result=client.get(url+'/result').raise_for_status().json()
    entries={s['id']:[s['name'],[]] for s in result['sheets']}
    offset=0
    while True:
        batch=client.get(url+'/differences',params={'offset':offset,'limit':200}).raise_for_status().json()
        for d in batch['items']:entries[d['sheet_id']][1].append(d)
        offset+=len(batch['items'])
        if offset==batch['total']:break
        assert batch['items']
    sizes={}
    for path,magic in (('/report',b'%PDF'),('/export/new?format=xlsx',b'PK')):
        data=client.get(url+path).raise_for_status().content
        assert data.startswith(magic)
        sizes[path]=len(data)
    client.delete(url).raise_for_status()
    return [dict(seconds=elapsed,stages=stages,sizes=sizes,id=job['id']),list(entries.values())]
with concurrent.futures.ThreadPoolExecutor(2) as pool:
    print(json.dumps(list(pool.map(run,range(2)))))
"""
        results = json.loads(
            call(
                "run",
                "--rm",
                "-i",
                "--network",
                "container:" + broker,
                image,
                "python",
                "-c",
                code,
                body=body,
            )
        )
        assert results[0][0]["id"] != results[1][0]["id"]
        OUT.mkdir(exist_ok=True, parents=True)
        for i, (_, records) in enumerate(results):
            actual = project(records)
            (OUT / f"isolated-{i}.json").write_text(
                json.dumps(actual, ensure_ascii=False), encoding="utf-8"
            )
            evaluate(json.loads((SAMPLES / "expected_matrix.json").read_text("utf-8")), actual)
        metrics = [info for info, _ in results]
        report = {
            "jobs": metrics,
            "peak_bytes": {
                name: int(call("exec", container, "cat", "/sys/fs/cgroup/memory.peak"))
                for name, container in (("worker", worker), ("api", api))
            },
        }
        (OUT / "timing.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
        assert max(j["stages"]["Чтение Excel"] for j in metrics) < min(
            j["stages"]["Завершено"] if "Завершено" in j["stages"] else max(j["stages"].values())
            for j in metrics
        )
    finally:
        subprocess.run([docker, "rm", "-fv", api, worker, broker], capture_output=True, timeout=45)
        subprocess.run([docker, "volume", "rm", volume], capture_output=True, timeout=20)
