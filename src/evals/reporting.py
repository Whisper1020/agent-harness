import csv
import hashlib
import json
import os
import platform
import subprocess
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile

from .drivers import effective_config, resolve
from .metrics import metrics
from .schemas import TrialResult


def now():
    return datetime.now(UTC).isoformat()


def git(*args):
    try:
        return (
            subprocess.check_output(
                ["git", *args],
                cwd=Path(__file__).parent,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            .decode("utf8")
            .strip()
        )
    except (OSError, subprocess.SubprocessError):
        return None


def manifest(plan):
    cfg = plan.config
    model = plan.models.select_model(cfg.model_alias)
    status = git("status", "--porcelain")
    return dict(
        schema=1,
        freeze_sha256=hashlib.sha256(
            (
                Path(__file__).resolve().parents[2] / "datasets/manifest.json"
            ).read_bytes()
        ).hexdigest()
        if cfg.suite
        else None,
        suite=cfg.suite,
        dataset_version="16.3.0" if cfg.suite else None,
        experiment=cfg.experiment_id,
        started=now(),
        ended=None,
        commit=git("rev-parse", "HEAD"),
        dirty=None if status is None else bool(status),
        python=platform.python_version(),
        versions={p: version(p) for p in ("agent-harness", "pydantic", "openai")},
        dataset_sha256=plan.fingerprint,
        config_sha256=plan.config_hash,
        configuration=cfg.model_dump(exclude={"dataset", "models_file", "output_dir"}),
        model_config=model.model_dump(),
        metering="provider" if cfg.mode == "live" else "synthetic",
        model_alias=cfg.model_alias,
        model=model.id,
        protocol=plan.models.providers[model.provider].api_protocol,
        mode=cfg.mode,
        seed=cfg.seed,
        order=cfg.order,
        profiles=[p.name for p in cfg.profiles],
        effective={
            f"{t.case_id}/{t.profile}": effective_config(
                *resolve(plan, t), mode=cfg.mode
            )
            for t in plan.trials
        },
        cases={
            k: c.model_dump(
                include={
                    "category",
                    "source",
                    "benchmark",
                    "split",
                    "environment_id",
                    "fixture_id",
                    "scenario_id",
                    "allow_memory",
                }
            )
            for k, c in plan.cases.items()
        },
        trials=[t.model_dump() for t in plan.trials],
    )


def write_json(path, data):
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    with NamedTemporaryFile(
        "w", dir=path.parent, encoding="utf8", delete=False
    ) as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    Path(stream.name).replace(path)


def report(folder, *, extensions=None):
    folder = Path(folder)
    meta = json.loads((folder / "manifest.json").read_text("utf8"))
    if meta["schema"] != 1 or meta["mode"] not in ("mock", "live"):
        raise ValueError("Unsupported manifest")
    rows = [
        TrialResult.model_validate_json(s)
        for s in (folder / "results.jsonl").read_text("utf8").splitlines()
    ]
    if any(r.mode != meta["mode"] for r in rows):
        raise ValueError("Mixed evaluation modes")
    stats = metrics(meta, rows, extensions=extensions)
    if any(
        (folder / name).is_symlink()
        for name in ("metrics.json", "summary.csv", "report.md")
    ):
        raise ValueError("Unsafe output")
    write_json(folder / "metrics.json", stats)
    fields = [
        "profile",
        "planned",
        "executed",
        "valid",
        "successful",
        "failed",
        "partial",
        "infrastructure",
        "interrupted",
        "success_rate",
        "plan_success",
        "requests",
        "executions",
        "input_tokens",
        "output_tokens",
        "p50",
        "p95",
    ]
    modern = meta.get("dataset_version") in ("16.2.2", "16.3.0")
    public = modern and meta["suite"] in ("e1", "e2", "e3", "e3a")
    headers = []
    if modern:
        fields.extend(["agent_p50", "agent_p95"])
        headers.extend(["Agent P50 秒", "Agent P95 秒"])
    if public:
        fields.extend(
            [
                "scored",
                "missing",
                "coverage",
                "rate",
                "benchmark_end_to_end",
                "strict_rate",
            ]
        )
        headers.extend(
            ["已判分", "缺分", "判分覆盖率", "投影通过率", "端到端投影", "严格成功率"]
        )
    lines = [
        "# Agent Harness 离线评测",
        "",
        "模拟模型，Token 是合成计量，耗时仅反映本机执行。不能据此评价真实模型或推断显著性。",
        "",
        f"计划 {stats['overall']['planned']}，已执行 {len(rows)}。有效试验包含任务失败、预算耗尽及超时。",
        "",
        "| 策略 | 计划 | 已执行 | 有效 | 成功 | 失败 | 部分完成 | 基础设施异常 | 中断 | 有效成功率 | 计划成功率 | 请求 | 执行工具 | 模拟输入 | 模拟输出 | P50 秒 | P95 秒 |"
        + "".join(f" {h} |" for h in headers),
        "|" + " --- |" * len(fields),
    ]
    with (folder / "summary.csv").open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(fields)
        for name, g in stats["profiles"].items():
            all_ = g["all"]
            data = {
                **g,
                "profile": name,
                **all_["counts"],
                **all_["usage"]["all"],
                **all_["seconds"],
            }
            if modern:
                agent = all_.get("stage_seconds", {}).get("agent", {})
                data.update(agent_p50=agent.get("p50"), agent_p95=agent.get("p95"))
                if public:
                    data.update(g.get("diagnostics", {}).get("bfcl", {}))
            values = [data.get(k) for k in fields]
            writer.writerow(values)
            lines.append(
                "| "
                + " | ".join(
                    "未知"
                    if x is None
                    else str(round(x, 5) if isinstance(x, float) else x)
                    for x in values
                )
                + " |"
            )
    lines.extend(
        [
            "",
            "## 配对对照",
            "",
            "差值按后者减前者计算。基线为零或没有有效配对时相对变化未定义。",
        ]
    )
    for pair in stats["comparisons"]:
        d = pair["success"]
        delta = (
            f"{100 * d['delta']:+.2f} 个百分点"
            if d.get("delta") is not None
            else "未知"
        )
        relative = f"{d['relative']:+.2%}" if d.get("relative") is not None else "未知"
        lines.append(
            f"- {pair['left']} → {pair['right']}，有效配对 {pair['pairs']}，成功率差值 {delta}，相对变化 {relative}"
        )
    if meta.get("suite"):
        lines.extend(
            [
                "",
                "## 专项诊断",
                "",
                "仅验证机制。公开任务运行的是固定只读探针，官方参考回放另行验收。",
            ]
        )
        for name, g in stats["profiles"].items():
            d = g.get("diagnostics", {})
            usage = g["all"]["usage"]
            lines.extend(["", f"### {name}", ""])
            if "bfcl" in d:
                x = d["bfcl"]
                lines.append(
                    f"官方业务投影通过 {x['passed']:g}/{x['scored']}，非目录业务调用 {x['foreign_calls']} 次，搜索 {x['searches']} 次，发生压缩 {d['context']['triggered']} 项。"
                )
                if "coverage" in x:
                    lines.append(
                        f"有效 {x['valid']}，缺分 {x['missing']}，端到端投影通过 {x['benchmark_passes']}。参数错误 {x['invalid_arguments']}，业务拒绝 {x['business_error_count']}，已纠正 {x['recovered_errors']}，未纠正 {x['unrecovered_errors']}，输出或状态不符 {x['output_mismatch'] + x['state_mismatch']}。"
                    )
            if "discovery" in d:
                q = d["discovery"]
                lines.append(
                    f"Run 目标命中 {q['run_hits']}/{q['run_targets']}，搜索命中 {q['hit_searches']}/{q['run_searches']}，激活后实际执行 {q['activated_used']}/{q['run_activated']}。"
                )
            if "mid_task" in d.get("context", {}):
                c = d["context"]
                lines.append(
                    f"首请求前压缩 {c['before_first']}，任务中压缩 {c['mid_task']}，重复开启 {c['repeat_effects']}。"
                )
                if c["retention_trials"]:
                    lines.append(
                        f"压缩后编号保留 {c['fact_retention']:.1%}，约束保留 {c['constraint_retention']:.1%}。"
                    )
            if modern:
                lines.append("阶段中位数以秒计，存在嵌套和并发，不可相加。")
                lines.extend(
                    f"- {key} 为 {v['p50']:.6f} 秒，观测 {v['n']} 项。"
                    for key, v in g["all"].get("stage_seconds", {}).items()
                )
            if "memory" in d:
                m = d["memory"]
                lines.append(
                    "自动新增 Precision / Recall 为 "
                    + " / ".join(
                        "不适用" if m[k] is None else f"{m[k]:.2%}"
                        for k in ("precision", "recall")
                    )
                    + "。"
                )
            for field in ("main", "summary", "memory", "all"):
                u = usage[field]
                lines.append(
                    f"- {field} 共 {u['requests']} 次请求，合成输入 {u['input_tokens'] if u['input_tokens'] is not None else '未知'}，合成输出 {u['output_tokens'] if u['output_tokens'] is not None else '未知'}。"
                )
    lines.extend(["", "## 未成功的试验", ""])
    lines.extend(
        f"- {r.case_id} / {r.profile} / {r.repetition} · {r.status} · {r.reason} · [轨迹]({r.trace})"
        for r in rows
        if not r.success
    )
    if meta["mode"] == "live":
        lines[0] = "# Agent Harness 真实模型评测"
        lines[2] = (
            "OpenAI Responses · GPT-6.2 Sol。计量来自响应 Usage，未知项保持缺失。"
        )
        lines = [
            line.replace("模拟输入", "实际输入")
            .replace("模拟输出", "实际输出")
            .replace("合成输入", "实际输入")
            .replace("合成输出", "实际输出")
            .replace(
                "仅验证机制。公开任务运行的是固定只读探针，官方参考回放另行验收。",
                "真实调用。官方业务投影与严格评分分开记录。",
            )
            for line in lines
        ]
    (folder / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")
    return stats
