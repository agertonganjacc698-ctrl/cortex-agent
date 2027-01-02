#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
cd "$ROOT"

usage() {
  cat <<'HELP'
CPY=/path/to/python bash scripts/verify.sh [--quick | --only-groups] [--group NAME]...
  默认跑 diff、Ruff（cortex_agent）、分层检查、指定组和双目录 pytest。
  --quick 跳过末尾的双目录 pytest，--all-ruff 扩展 Ruff 到全仓。
  --only-groups 只跑指定组，不运行默认步骤。
  --group m01、g0 至 g7 可重复指定，g3-g6 包含迁移共测和 G3 至 G6 全组。
  --group g8 跑收集、分套及双序测试，不代表终验签发。
  --label 名称 设置 tmp/ 日志后缀，--no-log 不保存，-- 后追加 pytest 参数。
HELP
}
die() { echo "$1" >&2; exit 2; }
QUICK=0 ALL_RUFF=0 ONLY=0 SAVE_LOG=1 LABEL=verify
TEST_GROUPS=() EXTRA_TESTS=()
while (( $# )); do
  case "$1" in
    --quick) QUICK=1 ;;
    --all-ruff) ALL_RUFF=1 ;;
    --only-groups) ONLY=1 ;;
    --no-log) SAVE_LOG=0 ;;
    --label|--group)
      [[ -n "${2:-}" && "$2" != -* ]] || die "$1 缺少参数"
      if [[ "$1" == --label ]]; then
        LABEL="$2"
      else
        case "$2" in
          m01|g[0-8]|g3-g6) TEST_GROUPS+=("$2") ;;
          *) die "未知测试组 $2，请查看 --help" ;;
        esac
      fi
      shift ;;
    --help|-h) usage; exit 0 ;;
    --) shift; EXTRA_TESTS=("$@"); break ;;
    *) die "未知选项 $1，请查看 --help" ;;
  esac
  shift
done
if (( ONLY )); then
  (( ${#TEST_GROUPS[@]} )) || die "--only-groups 需要 --group"
  (( !QUICK && !ALL_RUFF && !${#EXTRA_TESTS[@]} )) || die "--only-groups 不接受额外检查"
fi

PY="${CPY:-$ROOT/.venv/bin/python3}"
if [[ -z "${CPY:-}" && ! -x "$PY" ]]; then
  PY="$ROOT/.venv/bin/python"
  [[ -x "$PY" ]] || PY="$(command -v python3 || command -v python || true)"
fi
[[ -x "$PY" && -f "$PY" ]] || die "请用 CPY 指定可执行的 Python 路径"

PY_BIN="$(cd "$(dirname "$PY")" && pwd -P)"
ISOLATED="$(mktemp -d /tmp/cortex-verify.XXXXXXXX)"
trap 'rm -rf "$ISOLATED"' EXIT
mkdir -p "$ISOLATED"/{home,cortex,tmp,pt,ruff-cache}
run_isolated_py() {
  env -i PATH="$PY_BIN:/usr/bin:/bin:/usr/sbin:/sbin" HOME="$ISOLATED/home" \
    CORTEX_HOME="$ISOLATED/cortex" TMPDIR="$ISOLATED/tmp" RUFF_CACHE_DIR="$ISOLATED/ruff-cache" \
    PYTEST_DEBUG_TEMPROOT="$ISOLATED/pt" PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 PYTHONUTF8=1 \
    HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="127.0.0.1,localhost" \
    "$PY" -B "$@"
}

STAMP="$(date +%Y%m%dT%H%M%S)"
SAFE_LABEL="$(printf '%s' "$LABEL" | tr -c 'A-Za-z0-9._-' '-')"
LOG_DIR=""
record_meta() {
  [ -n "$LOG_DIR" ] || return 0
  local meta="$LOG_DIR/meta.txt"
  {
    echo "timestamp=$STAMP"
    echo "label=$SAFE_LABEL"
    echo "root=$ROOT"
    echo "only_groups=$ONLY"
    echo "quick=$QUICK"
    echo "all_ruff=$ALL_RUFF"
    echo "groups=${TEST_GROUPS[*]:-(none)}"
    echo "extra_tests=${EXTRA_TESTS[*]:-(none)}"
    echo "head=$(git rev-parse HEAD 2>/dev/null || echo unknown)"
    echo "branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    echo "python_bin=$PY"
    echo "python=$(run_isolated_py -c 'import platform, sys; print(platform.platform(), sys.version.replace("\n", " "))' 2>&1)"
    echo "pytest=$(run_isolated_py -m pytest --version 2>&1 | tr '\n' ' ')"
    (( ONLY )) || echo "ruff=$(run_isolated_py -m ruff --version 2>&1 | tr '\n' ' ')"
    echo "d01_fingerprint=$(run_isolated_py -c '
import hashlib, pathlib, subprocess
root = pathlib.Path(".").resolve()
tracked = subprocess.check_output(["git", "ls-files", "cortex_agent", "tests", "scripts", "pyproject.toml"], text=True).splitlines()
untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "cortex_agent", "tests", "scripts", "pyproject.toml"], text=True).splitlines()
paths = sorted(set(tracked) | set(untracked))
h = hashlib.sha256()
count = 0
for rel in paths:
    p = root / rel
    if p.is_file():
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        h.update(f"{rel} {digest}\n".encode("utf-8"))
        count += 1
print(f"files={count} sha256={h.hexdigest()}")
' 2>&1)"
    echo "--- git diff --stat ---"
    git diff --stat 2>&1 || true
    echo "--- git status --short ---"
    git status --short 2>&1 || true
  } > "$meta"
}

if (( SAVE_LOG )); then
  mkdir -p "$ROOT/tmp"
  LOG_DIR="$(mktemp -d "$ROOT/tmp/$STAMP-$SAFE_LABEL.XXXXXXXX")"
  record_meta
fi

failed=() STEP_ROWS=()
run_step() {
  local name="$1" num rc=0 status=PASS log_file last="" start=$SECONDS
  shift
  num="$(printf '%02d' "$((${#STEP_ROWS[@]} + 1))")"
  echo "== [$num] $name"
  if (( SAVE_LOG )); then
    log_file="$LOG_DIR/$num-${name//:/_}.log"
    "$@" 2>&1 | tee "$log_file" || rc=$?
    last="$(tail -n 1 "$log_file" | tr '|' '/' | cut -c1-120)"
    printf '%s\t%ss\t%s\t%s\t%s\n' "$rc" "$((SECONDS-start))" "$name" "$log_file" "$*" >> "$LOG_DIR/commands.rc"
  else
    "$@" || rc=$?
  fi
  if (( rc )); then
    status=FAIL
    failed+=("$name (exit=$rc)")
  fi
  echo "-- $status $name (exit=$rc)"
  STEP_ROWS+=("| $num | $name | $status | $rc | $((SECONDS-start))s | $last |")
}

run_pytest_step() {
  local name="$1"
  shift
  run_step "$name" run_isolated_py -m pytest -p no:cacheprovider -q -rs "$@"
}

run_group() {
  local grp="$1" sub
  case "$grp" in
    m01)
      run_pytest_step "group:m01" \
        tests/test_service_routing.py tests/test_use_tools_off.py tests/test_runtime_parity.py
      ;;
    g0)
      run_group m01
      run_pytest_step "group:g0-2" \
        tests/test_plan_injection.py tests/test_progress_narration.py tests/test_critique_gate.py tests/test_goal_mode.py
      run_pytest_step "group:g0-3" \
        tests/test_thinking.py tests/test_robustness.py tests/test_reasoning_and_verify.py tests/test_parallel_dispatch.py tests/test_model_override.py
      ;;
    g1)
      run_pytest_step "group:g1-1" \
        tests/test_self_manage.py tests/test_retrieval_service.py tests/test_vision_tiers.py
      run_pytest_step "group:g1-2" \
        tests/test_serve_workers.py tests/test_ops_bridge_v2.py
      run_pytest_step "group:g1-3" \
        tests/test_service_readiness.py tests/test_live_turn.py tests/test_service_stage_events.py tests/test_ask_user_question.py
      ;;
    g2)
      run_pytest_step "group:g2-1" \
        tests/test_context_sessions.py tests/test_midturn_compaction.py
      run_pytest_step "group:g2-2" \
        tests/test_memory_serve_wiring.py tests/test_memory_auto_recall.py tests/test_injection_precision.py tests/test_skills.py tests/test_task_scope.py
      ;;
    g3-g6)
      run_pytest_step "group:g3-g6" \
        tests/test_parity_rest.py tests/test_subagent.py tests/test_runtime_parity.py tests/test_retrieval_service.py
      for sub in g3 g4 g5 g6; do run_group "$sub"; done
      ;;
    g3)
      run_pytest_step "group:g3" \
        tests/test_use_tools_off.py tests/test_subagent.py tests/test_subagent_roles.py tests/test_subagent_parallel.py tests/test_ops_bridge_v2.py tests/test_mcp_chat_tools.py
      ;;
    g4)
      run_pytest_step "group:g4-1" \
        tests/test_mcp_write.py tests/test_approvals.py
      run_pytest_step "group:g4-2" \
        tests/test_plan_mode.py tests/test_action_queue.py tests/test_tool_dispatch_result.py
      run_pytest_step "group:g4-3" \
        tests/test_rule_engine.py tests/test_shadow.py cortex_agent/evals/test_rules_ads.py cortex_agent/evals/test_shadow.py
      run_pytest_step "group:g4-4" \
        tests/test_exec_sandbox.py tests/test_tools_general.py tests/test_runtime_parity.py tests/test_approval_flow.py cortex_agent/evals/test_approval_safety.py
      ;;
    g5)
      run_pytest_step "group:g5-1" \
        tests/test_git_workflow.py tests/test_code_review.py tests/test_engineering_context.py tests/test_parity_rest.py tests/test_runtime_parity.py
      run_pytest_step "group:g5-2" \
        tests/test_service_code_workspace.py tests/test_code_agent.py tests/test_code_nav_tools.py tests/test_code_edit_tools.py tests/test_subagent_roles.py
      ;;
    g6)
      run_pytest_step "group:g6-1" \
        tests/test_approval_tiers_and_context.py
      run_pytest_step "group:g6-2" \
        tests/test_stream_json.py tests/test_stdio_control.py tests/test_session_import.py tests/test_vision_tiers.py tests/test_retrieval_service.py tests/test_auth_web_login.py
      ;;
    g7)
      run_pytest_step "group:g7" \
        tests/test_approval_flow.py tests/test_tools_general.py
      ;;
    g8)
      run_pytest_step group:g8-collect --collect-only tests cortex_agent/evals
      run_pytest_step group:g8-tests tests
      run_pytest_step group:g8-evals cortex_agent/evals
      run_pytest_step group:g8-forward tests cortex_agent/evals
      run_pytest_step group:g8-reverse cortex_agent/evals tests
      ;;
  esac
}

if (( !ONLY )); then
  run_step git-diff-check git diff --check
  if (( ALL_RUFF )); then
    run_step ruff-check-all run_isolated_py -m ruff check .
  else
    run_step ruff-check-cortex_agent run_isolated_py -m ruff check cortex_agent
  fi
  run_step check-constitution run_isolated_py scripts/check_constitution.py
fi
if (( ${#TEST_GROUPS[@]} )); then
  for grp in "${TEST_GROUPS[@]}"; do run_group "$grp"; done
fi
if (( ${#EXTRA_TESTS[@]} )); then
  run_pytest_step extra-tests "${EXTRA_TESTS[@]}"
fi
if (( !ONLY && !QUICK )) && [[ " ${TEST_GROUPS[*]:-} " != *" g8 "* ]]; then
  run_pytest_step full-tests-and-evals tests cortex_agent/evals
fi

if (( SAVE_LOG )); then
  {
    echo "# 本次检查 · $SAFE_LABEL"
    echo "失败 ${#failed[@]} 项。环境见 meta.txt，退出码见 commands.rc。"
    echo
    echo '| # | 步骤 | 状态 | 退出码 | 耗时 | 末行输出 |'
    echo '|---:|---|---|---:|---:|---|'
    printf '%s\n' "${STEP_ROWS[@]}"
  } > "$LOG_DIR/summary.md"
  echo "证据目录：$LOG_DIR"
fi
if (( ${#failed[@]} )); then
  printf '失败：%s\n' "${failed[@]}"
  exit 1
fi
echo '本次所选检查通过。'
