"""Check the local API manual, links and optionally a candidate source archive."""

import argparse
import ast
import dataclasses
import inspect
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
API = DOCS / "api"


def anchors(text):
    """GitHub-style anchors for the ATX headings used in this manual."""
    titles = {}
    for title in re.findall(r"^#{1,6} +(.+)$", text, re.MULTILINE):
        base = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        key = base
        n = 0
        while key in titles:
            n += 1
            key = f"{base}-{n}"
        titles[key] = title
    return titles


def check_links(pages):
    prose = {
        p: re.sub(r"^```.*?^```", "", t, flags=re.MULTILINE | re.DOTALL)
        for p, t in pages.items()
    }
    headings = {p: anchors(t) for p, t in prose.items()}
    for page, text in prose.items():
        for label, url in re.findall(r"\[([^\]\n]*)\]\(([^)\n]+)\)", text):
            ref = urlsplit(url)
            if ref.scheme or ref.netloc:
                continue
            target = (page.parent / unquote(ref.path)).resolve() if ref.path else page
            anchor = unquote(ref.fragment)
            if not target.is_relative_to(ROOT):
                # Archived reviews can link to artifacts outside this checkout.
                continue
            if not target.exists():
                yield f"{page.name}: missing target {url}"
            elif anchor and target in headings:
                title = headings[target].get(anchor)
                if not title:
                    yield f"{page.name}: missing heading {url}"
                elif (
                    page == API / "README.md"
                    and label.startswith("`")
                    and title.split()[0].split(".")[-1] != label.strip("`")
                ):
                    yield f"{page.name}: {label} links to {title} ({url})"
            elif anchor:
                match = re.fullmatch(r"L(\d+)(?:-L(\d+))?", anchor)
                if not match or not target.is_file():
                    yield f"{page.name}: unsupported anchor {url}"
                else:
                    start, end = match.groups()
                    if (
                        not 1
                        <= int(start)
                        <= int(end or start)
                        <= len(target.read_bytes().splitlines())
                    ):
                        yield f"{page.name}: invalid line range {url}"


def signature(name, obj, package):
    """Render runtime defaults without evaluating code from the manual or factories."""
    sig = inspect.signature(obj)
    params = [
        p
        for p in sig.parameters.values()
        if p.name != "self" and not p.name.startswith("_")
    ]
    if name == "AgentSession.run" and params[-1].kind == inspect.Parameter.VAR_KEYWORD:
        # The documented options are forwarded to turn() in Python 3.10 too.
        params[-1:] = list(
            inspect.signature(package.AgentSession.turn).parameters.values()
        )[1:]
    result = inspect.Signature.empty if inspect.isclass(obj) else sig.return_annotation
    text = str(sig.replace(parameters=params, return_annotation=result))
    for ann in [p.annotation for p in params] + [result]:
        if isinstance(ann, str):
            text = text.replace(repr(ann), ann)
    if inspect.isclass(obj) and dataclasses.is_dataclass(obj):
        for field in dataclasses.fields(obj):
            factory = field.default_factory
            if (
                field.init
                and factory is not dataclasses.MISSING
                and not field.name.startswith("_")
            ):
                expr = {list: "[]", dict: "{}"}.get(
                    factory, f"{getattr(factory, '__name__', '')}()"
                )
                text = text.replace("<factory>", expr, 1)
    if name in ("AgentSession.turn", "AgentSession.run"):
        text = text.replace("[Any]", "[U]")
    if name == "AgentRun.steer" and inspect.isfunction(obj):
        text = text.replace(
            "InputKind", repr(obj.__globals__["InputKind"]).removeprefix("typing.")
        )
    if hasattr(obj, "__wrapped__"):
        text = text.replace("Iterator[", "ContextManager[", 1)
    return ("async " if inspect.iscoroutinefunction(obj) else "") + name + text


def normalized(signature_text):
    """Normalize whitespace, quote style and trailing commas, never eval defaults."""
    code = re.sub(r"\s+#.*$", "", signature_text, flags=re.MULTILINE)
    head, args = code.split("(", 1)
    fn = ast.parse(f"def f({args.strip()}: pass").body[0]
    assert isinstance(fn, ast.FunctionDef)
    return head, ast.unparse(fn.args), ast.unparse(fn.returns) if fn.returns else None


def fields(cls):
    if dataclasses.is_dataclass(cls):
        return {field.name for field in dataclasses.fields(cls)}
    return {
        node.attr
        for node in ast.walk(ast.parse(inspect.getsource(cls)))
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    }


def check_api(pages, package):
    index = pages[API / "README.md"]
    sections = {}
    signatures = {}
    for path, text in pages.items():
        if path.parent != API:
            continue
        for section in re.split(r"(?m)^## ", text)[1:]:
            key = section.split()[0]
            sections[key] = section
            for block in re.findall(
                r"^```text\n(.*?)^```", section, re.MULTILINE | re.DOTALL
            ):
                signatures[block.partition("(")[0].removeprefix("async ")] = (
                    block.strip()
                )

    exports = set(package.__all__)
    methods = {}
    count = 0
    for name in sorted(exports):
        obj = getattr(package, name)
        if name not in sections or f"[`{name}`](" not in index:
            yield f"{name}: missing API section or index entry"
        if not inspect.isclass(obj):
            methods[name] = obj
            continue
        attrs = fields(obj)
        for key, member in vars(obj).items():
            if key.startswith("_"):
                continue
            if isinstance(member, property):
                attrs.add(key)
            elif inspect.isfunction(member) or isinstance(
                member, (staticmethod, classmethod)
            ):
                methods[f"{name}.{key}"] = getattr(obj, key)
        mentioned = set(re.findall(r"\b[A-Za-z_]\w*\b", sections.get(name, "")))
        for attr in sorted(attrs):
            if not attr.startswith("_"):
                count += 1
                if attr not in mentioned:
                    yield f"{name}.{attr}: missing attribute"

    for key in methods.keys() - signatures.keys():
        yield f"{key}: missing signature"
    for key, text in signatures.items():
        if key not in methods and key not in exports:
            yield f"{key}: undocumented in source"
            continue
        obj = methods[key] if key in methods else getattr(package, key)
        actual = signature(key, obj, package)
        try:
            if normalized(text) != normalized(actual):
                yield f"{key}: expected {actual}"
        except (ValueError, SyntaxError) as exc:
            yield f"{key}: invalid signature ({exc})"
    print(
        f"{len(exports)} exports, {len(methods)} functions/methods, {count} attributes, {len(signatures)} signatures"
    )


def check_archive(path):
    files = [
        ROOT / n
        for n in (
            "README.md",
            "CHANGELOG.md",
            "ORIGIN.md",
            "LICENSE",
            "pyproject.toml",
            "src/yawn_agent/py.typed",
        )
    ]
    for pattern in (
        "src/yawn_agent/**/*.py",
        "examples/*.py",
        "scripts/*.py",
        "integrations/*/README.md",
        "integrations/yawn-agent-inference/examples/*.py",
        "integrations/yawn-agent-inference/src/**/*.py",
        "integrations/yawn-agent-inference/tests/*.py",
        "tests/*.py",
        "docs/**/*.md",
        "docs/**/*.json",
    ):
        files.extend(ROOT.glob(pattern))
    with tarfile.open(path, "r:gz") as archive:
        members = {entry.name: entry for entry in archive if entry.isfile()}
        for file in files:
            name = file.relative_to(ROOT).as_posix()
            entry = members.get(f"{path.name.removesuffix('.tar.gz')}/{name}")
            content = archive.extractfile(entry) if entry else None
            if content is None:
                yield f"sdist: missing {name}"
            elif content.read() != file.read_bytes():
                yield f"sdist: stale {name}"
    print(f"{len(files)} source archive files compared")


def run_examples(guide):
    """Only execute the reviewed offline guide chapters, never the provider setup."""
    offline = {
        "第一次对话",
        "独立并发",
        "第一支团队",
        "管理会话和上下文",
        "让模型调用工具",
        "结构化回答和自动纠错",
        "流式输出",
        "运行中纠偏",
        "审批和写入对账",
        "保存和恢复",
        "多成员协作",
        "接入已有应用",
        "排查未完成的任务",
    }
    count = 0
    with tempfile.TemporaryDirectory() as directory:
        for section in re.split(r"(?m)^## ", guide)[1:]:
            title = section.splitlines()[0]
            if title not in offline:
                continue
            for code in re.findall(
                r"^```python\n(.*?)^```", section, re.MULTILINE | re.DOTALL
            ):
                prefix = f"import sys; sys.path[:0] = [{str(ROOT / 'src')!r}, {str(ROOT)!r}]\n"
                subprocess.run(
                    [sys.executable, "-I", "-B", "-X", "utf8", "-c", prefix + code],
                    check=True,
                    cwd=directory,
                    timeout=20,
                )
                count += 1
                offline.discard(title)
    print(f"{count} offline guide scripts passed")
    if offline:
        raise SystemExit(f"Missing offline guide scripts: {sorted(offline)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sdist",
        type=Path,
        help="compare local files with a .tar.gz built from this tree",
    )
    parser.add_argument(
        "--examples", action="store_true", help="run trusted offline guide scripts"
    )
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "src"))
    import yawn_agent

    pages = {
        p: p.read_text(encoding="utf-8")
        for p in [*DOCS.rglob("*.md"), *ROOT.glob("*.md")]
    }
    errors = [*check_links(pages), *check_api(pages, yawn_agent)]
    if args.sdist:
        errors.extend(check_archive(args.sdist))
    if errors:
        raise SystemExit("\n".join(errors))
    if args.examples:
        run_examples(pages[DOCS / "guide" / "README.md"])
    print(f"{len(pages)} Markdown pages checked")


if __name__ == "__main__":
    main()
