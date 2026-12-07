import hashlib
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

from wire_model import Model

VERSION = "6.0.0-beta.2"
ASSETS = {
    "pack": ("paperspine-skills-pack-" + VERSION + ".zip",
             "059ccbdf2251321eecf8c1d726d387c62d14ed4244b9a33e0736059d07feeb88"),
    "web": ("paperspine-web-plugin-" + VERSION + "-windows-x64.zip",
            "060b8507960997a23b5333b6e2e610540dc38fa5eeac2deec5401731f24ec47c"),
}
TARGETS = ("paper-spine", "paper-spine-followwriting")
ROOT = Path(tempfile.mkdtemp(prefix="paperspine-native-", dir=os.getenv("RUNNER_TEMP")))
WORK = ROOT / "paper"
WORK.mkdir()
ENV = dict(os.environ, CODEX_HOME=str(ROOT / "codex"), DSH_HOME=str(ROOT / "dsh"),
           CLAUDE_CONFIG_DIR=str(ROOT / "claude"), CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
           DISABLE_AUTOUPDATER="1", OTEL_SDK_DISABLED="true", PYTHONUTF8="1")
RESULTS = []


def run(args, timeout=100, require=True):
    proc = subprocess.run(list(map(str, args)), cwd=WORK, env=ENV, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    if require and proc.returncode:
        raise RuntimeError(f"exit {proc.returncode}: {(proc.stderr or proc.stdout)[-2400:]}")
    return proc


def result(name, ok, info=""):
    line = f"{'PASS' if ok else 'FAIL'} | {name} | {info}"
    print(line, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write("- " + line.replace("\n", " ")[:900] + "\n")
    RESULTS.append(ok)


def npm_package(client):
    packages = {"codex":"@openai/codex", "claude":"@anthropic-ai/claude-code", "dsh":"@deepseek-ai/dsh"}
    global_root = Path(run([shutil.which("npm"), "root", "-g"]).stdout.strip())
    root = global_root / packages[client]
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    print("Installed client:", package["name"], package["version"], flush=True)
    if client == "codex" and os.name == "nt":
        # edition_manager invokes 'codex' with CreateProcess, which needs its native executable on PATH.
        candidates = list(root.rglob("codex.exe")) + list((global_root / "@openai").glob("codex-win*/**/codex.exe"))
        if candidates:
            ENV["PATH"] = str(candidates[0].parent) + os.pathsep + ENV["PATH"]
            return [str(candidates[0])]
    entry = package["bin"]
    entry = entry if isinstance(entry, str) else entry[client]
    path = root / entry
    if path.suffix in (".js", ".mjs", ".cjs") or path.open("rb").read(2) == b"#!":
        return [shutil.which("node"), str(path)]
    return [str(path)]


def install(kind, skills_root):
    name, digest = ASSETS[kind]
    archive = ROOT / name
    url = f"https://github.com/WUBING2023/PaperSpine/releases/download/v{VERSION}/{name}"
    urllib.request.urlretrieve(url, archive)
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == digest, "release digest mismatch"
    print("Test asset:", url, "sha256 =", digest, flush=True)
    unpack = ROOT / "release"
    with zipfile.ZipFile(archive) as bundle:
        bundle.extract("edition_manager.py", unpack)
        bundle.extract("stable_updater.py", unpack)
    args = [sys.executable, "-B", str(unpack / "edition_manager.py"), "--skills-root", str(skills_root),
            "install", str(archive), "--sha256", digest, "--no-auto-update"]
    if kind == "web":
        args.extend(["--profile-root", str(ROOT / "workbench-profile")])
    proc = run(args, timeout=220)
    print("Edition manager:", proc.stdout[:1200], flush=True)
    installed = json.loads(proc.stdout)
    assert installed["version"] == VERSION
    return Path(installed["manager"])


class Codex:
    def __init__(self, binary, model):
        # Preserve plugin and marketplace settings written by the release installer.
        overrides = {"model":"gpt-5.4", "model_provider":"fixture", "model_providers.fixture.name":"Local CI",
                     "model_providers.fixture.wire_api":"responses", "model_providers.fixture.base_url":model.url+"/v1",
                     "model_providers.fixture.supports_websockets":False}
        args = [arg for key, value in overrides.items() for arg in ("-c", key+"="+json.dumps(value))]
        self.proc = subprocess.Popen(binary + args + ["app-server", "--listen", "stdio://"], cwd=WORK, env=ENV,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
                                     text=True, encoding="utf-8", errors="replace", bufsize=1)
        self.messages = queue.Queue()
        self.next_id = 0

        def read():
            for line in self.proc.stdout:
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    print("Codex output:", line[:380])
            self.messages.put({"closed":True})

        threading.Thread(target=read, daemon=True).start()
        self.call("initialize", {"clientInfo":{"name":"v6-native-check","version":"1.0"},
                                 "capabilities":{"experimentalApi":True}})
        self.send({"method":"initialized"})

    def send(self, data):
        self.proc.stdin.write(json.dumps(data) + "\n")
        self.proc.stdin.flush()

    def until(self, match):
        end = time.monotonic() + 75
        while time.monotonic() < end:
            message = self.messages.get(timeout=max(0.1, end-time.monotonic()))
            if message.get("closed"):
                raise RuntimeError("Codex app-server ended")
            if match(message):
                return message
            if message.get("method") in ("error", "turn/completed"):
                print("Codex:", str(message)[:1000])
        raise TimeoutError("Codex app-server wait")

    def call(self, method, params):
        self.next_id += 1
        self.send({"id":self.next_id, "method":method, "params":params})
        msg = self.until(lambda m: m.get("id") == self.next_id)
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg["result"]

    def skills(self):
        data = self.call("skills/list", {"cwds":[str(WORK)],"forceReload":True})
        return {s["name"]:s["path"] for group in data["data"] for s in group["skills"] if s.get("enabled", True)}

    def invoke(self, name, path):
        thread = self.call("thread/start", {"cwd":str(WORK), "approvalPolicy":"never",
                                             "sandbox":"read-only", "ephemeral":True})["thread"]["id"]
        self.call("turn/start", {"threadId":thread,"input":[{"type":"text","text":"Use this skill on the sample."},
                  {"type":"skill","name":name,"path":path}]})
        end = self.until(lambda m: m.get("method") == "turn/completed" and m["params"]["threadId"] == thread)
        turn = end["params"]["turn"]
        if turn["status"] != "completed":
            raise RuntimeError(f"Codex turn: {turn.get('error')}")


def read_skills(client, binary, skills_root):
    entries = {}
    for name in TARGETS:
        text = (skills_root / name / "SKILL.md").read_text(encoding="utf-8")
        description = re.search(r"(?m)^description: (.+)$", text)[1]
        paragraph = next(l for l in text.split("---", 2)[2].splitlines() if len(l) > 90)
        entries[name] = (description, paragraph[:84])
    model = Model(entries)
    ENV.update(ANTHROPIC_BASE_URL=model.url, ANTHROPIC_API_KEY="ci-local-fixture",
               DEEPSEEK_BASE_URL=model.url, DEEPSEEK_API_KEY="ci-local-fixture")
    codex = None
    paths = {}
    found = set()
    if client == "codex":
        codex = Codex(binary, model)
        paths = codex.skills()
        found.update(paths)
    else:
        def native(prompt):
            if client == "claude":
                args = binary + ["-p", "--verbose", "--output-format", "stream-json", "--model",
                                 "claude-sonnet-4-6", prompt]
            else:
                args = binary + ["--profile", "headless", "--json", prompt]
            return run(args, timeout=95, require=False)

        try:
            proc = native("Report readiness.")
            for catalog, bodies in model.observed:
                if not bodies:
                    found.update(catalog)
            if client == "claude":
                for line in proc.stdout.splitlines():
                    try:
                        event = json.loads(line)
                        if event.get("type") == "system" and event.get("subtype") == "init":
                            found.update(event.get("skills", []))
                            found.update(event.get("slash_commands", []))
                    except ValueError:
                        pass
            if proc.returncode or not set(TARGETS).issubset(found):
                print("Discovery diagnostic:", proc.returncode,(proc.stderr or proc.stdout)[-1300:])
        except Exception as exc:
            print("Discovery diagnostic:", str(exc))
    for name in TARGETS:
        result(client + " discovery " + name, name in found)
    for name in TARGETS:
        before = len(model.observed)
        try:
            if codex:
                codex.invoke(name, paths[name])
                success = True
            else:
                proc = native("/" + name + " Use these sample results: method A 7 of 10, method B 6 of 10.")
                success = proc.returncode == 0 and "PAPERSPINE_NATIVE_OK" in proc.stdout
                if not success:
                    print("Invocation diagnostic:", proc.returncode,(proc.stderr or proc.stdout)[-1350:])
            saw = any(name in bodies for _, bodies in model.observed[before:])
            result(client + " invocation " + name, success and saw, f"completed={success}, released body in model request={saw}")
        except Exception as exc:
            result(client + " invocation " + name, False, str(exc))
    if codex:
        codex.proc.terminate()
    model.server.shutdown()


def workbench(manager, skills_root, binary):
    registered = run(binary + ["plugin","list","--marketplace","paperspine-editions","--json"])
    installed = json.loads(registered.stdout)["installed"]
    plugin = next(item for item in installed if item["pluginId"] == "paper-spine-web@paperspine-editions")
    assert plugin["version"] == "6.0.0-beta.2+2026111404" and plugin.get("enabled", True)
    result("Codex Web plugin registered", True, json.dumps(plugin)[:600])
    model = Model({"paper-spine-web":("Open or resume the optional local PaperSpine workbench",
                                       "Use the installed PaperSpine Skills Pack. Open the sibling")})
    codex = Codex(binary, model)
    try:
        paths = codex.skills()
        name, path = next((name, path) for name, path in paths.items()
                          if name.split(":")[-1] == "paper-spine-web")
        result("Codex discovers installed Web plugin skill", True, name)
        codex.invoke(name, path)
        assert any("paper-spine-web" in bodies for _, bodies in model.observed)
        result("Codex invokes installed Web plugin skill", True, name)
    finally:
        codex.proc.terminate()
        model.server.shutdown()
    def web(*args):
        proc = run([sys.executable,"-B",manager,"--skills-root",skills_root,"web",*args],timeout=120)
        return json.loads(proc.stdout)
    task = "v6-ci-" + os.getenv("GITHUB_RUN_ID", "local")
    title = "Native Windows Workbench " + task
    args = ROOT / "arguments.json"
    launch = web("launch")
    print("Launched:", launch.get("status"))
    try:
        args.write_text(json.dumps({"request":{"schema_version":"1.1","task_id":task,"expected_version":0,
                        "command_id":"ci-create","payload":{"mode":"open","title":title}}}), encoding="utf-8")
        opened = web("host","call","--task-id",task,"--tool","paperspine_open_task","--arguments-file",str(args))
        print("Create:", json.dumps(opened,ensure_ascii=True)[:1200])
        assert opened["result_type"] == "completed" and opened["task_id"] == task
        assert opened["projection"]["title"] == title and opened["task_version"] == 1
        args.write_text(json.dumps({"task_id":task}),encoding="utf-8")
        fetched = web("host","call","--task-id",task,"--tool","paperspine_get_task","--arguments-file",str(args))
        print("Read:", json.dumps(fetched,ensure_ascii=True)[:1200])
        assert fetched["task_id"] == task and fetched["title"] == title and fetched["task_version"] == 1
        url = launch["address"].rstrip("/") + "/api/v1/tasks/" + task
        with urllib.request.urlopen(url, timeout=15) as response:
            via_http = json.load(response)
        assert via_http["task_id"] == task and via_http["title"] == title and via_http["task_version"] == 1
        result("Workbench create and read persistent task through host and Web API", True, task)
    finally:
        web("stop")


def main():
    client = sys.argv[1]
    print("Platform:", platform.platform(), platform.machine(), "workflow commit:", os.getenv("GITHUB_SHA"),
          "Release:", VERSION, "Model: loopback fixture. Real model writing: untested.")
    binary = npm_package("codex" if client == "workbench" else client)
    version = run(binary + ["--version"], require=False, timeout=45)
    print("Executable version:", (version.stdout or version.stderr).strip()[:300])
    root = Path(ENV[{"codex":"CODEX_HOME","claude":"CLAUDE_CONFIG_DIR","dsh":"DSH_HOME",
                     "workbench":"CODEX_HOME"}[client]]) / "skills"
    root.mkdir(parents=True)
    manager = install("web" if client == "workbench" else "pack",root)
    if client == "workbench":
        workbench(manager, root, binary)
    else:
        read_skills(client, binary, root)
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
