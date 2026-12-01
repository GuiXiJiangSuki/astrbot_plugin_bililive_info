#!/usr/bin/env bash
#
# 汐汐工具箱 · AstrBot 插件「动态截图」环境一键修复
# ═══════════════════════════════════════════════════════════════
#
# 用途
# ────
# 容器重建（docker compose down/up、镜像更新）后，
# 下面这些东西会全部丢失，导致动态推送截图失败：
#   1. Playwright 的 Chromium 浏览器（约 115MB，装在 ~/.cache/ms-playwright）
#   2. Chromium 依赖的 13 个系统库（apt 装的，不在镜像里）
#   3. apt 包索引（重建后是空的，装库会报 Unable to locate package）
#
# 本脚本按顺序补齐这三样，并在最后做一次真实截图验证。
#
# 用法
# ────
#   bash /AstrBot/data/fix-chromium.sh
#
# 从宿主机执行：
#   docker exec astrbot bash /AstrBot/data/fix-chromium.sh
#
# 特性
# ────
# · 幂等：已经装好的部分会跳过，重复执行无副作用
# · 用国内镜像下载 Chromium（默认源经常卡住）
# · 自动清理上次安装中断残留的 __dirlock
# · 最后跑一次截图测试，明确告诉你成功还是失败
#
# ═══════════════════════════════════════════════════════════════

set -uo pipefail

# ── 配置 ──────────────────────────────────────────────────────
CONTAINER="${XIXI_CONTAINER:-astrbot}"
# Chromium 国内镜像（实测秒下；默认源 playwright.azureedge.net 常卡死）
PLAYWRIGHT_MIRROR="https://cdn.npmmirror.com/binaries/playwright"
# Chromium 运行所需系统库（Debian 13 trixie 已验证）
APT_PKGS=(
  libnspr4 libnss3
  libatk1.0-0 libatk-bridge2.0-0 libatspi2.0-0
  libcups2 libxcomposite1 libxdamage1 libxrandr2
  libgbm1 libpango-1.0-0 libcairo2 libasound2
)

# 颜色（非终端时自动关闭）
if [ -t 1 ]; then
  C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'
  C_DIM=$'\033[2m'; C_B=$'\033[1m'; C_0=$'\033[0m'
else
  C_OK=''; C_WARN=''; C_ERR=''; C_DIM=''; C_B=''; C_0=''
fi

ok()   { echo "${C_OK}  ✅ $*${C_0}"; }
warn() { echo "${C_WARN}  ⚠️  $*${C_0}"; }
err()  { echo "${C_ERR}  ❌ $*${C_0}"; }
dim()  { echo "${C_DIM}     $*${C_0}"; }
step() { echo; echo "${C_B}▸ $*${C_0}"; }

# 当前脚本是否在容器内执行
IN_CONTAINER=0
if [ -f /.dockerenv ] || [ "${HOSTNAME:-}" = "$CONTAINER" ]; then
  IN_CONTAINER=1
fi

# 统一执行入口：容器内直接跑，宿主机则 docker exec
run() {
  if [ "$IN_CONTAINER" = "1" ]; then
    bash -c "$*"
  else
    docker exec "$CONTAINER" bash -c "$*"
  fi
}

echo
echo "${C_B}═══ 汐汐工具箱 · 动态截图环境修复 ═══${C_0}"
if [ "$IN_CONTAINER" = "1" ]; then
  dim "执行位置：容器内"
else
  dim "执行位置：宿主机 → docker exec $CONTAINER"
fi

# ── 前置：容器是否在跑 ────────────────────────────────────────
if [ "$IN_CONTAINER" != "1" ]; then
  if ! docker ps --filter "name=^${CONTAINER}$" --format '{{.Names}}' | grep -qx "$CONTAINER"; then
    err "容器 $CONTAINER 未运行"
    dim "先启动容器再执行本脚本：docker start $CONTAINER"
    exit 1
  fi
  ok "容器 $CONTAINER 运行中"
fi

# ── 第 1 步：Playwright Python 包 ─────────────────────────────
step "1/5 检查 Playwright Python 包"
if run 'python3 -c "import playwright" 2>/dev/null'; then
  ver=$(run 'python3 -c "import importlib.metadata as m; print(m.version(\"playwright\"))"' 2>/dev/null)
  ok "已安装（$ver）"
else
  warn "未安装，开始安装…"
  if run 'pip install --no-cache-dir "playwright>=1.40.0" 2>&1 | tail -3'; then
    ok "Playwright 安装完成"
  else
    err "Playwright 安装失败"
    dim "手动执行：docker exec $CONTAINER pip install playwright"
    exit 1
  fi
fi

# ── 第 2 步：清理残留锁 ───────────────────────────────────────
step "2/5 清理安装残留锁"
# 上次安装被中断会留下 __dirlock，导致后续一直报 "An active lockfile is found"
lock_count=$(run 'ls -d /root/.cache/ms-playwright/__dirlock 2>/dev/null | wc -l' 2>/dev/null | tr -d ' \n')
if [ "${lock_count:-0}" -gt 0 ]; then
  # 先确认确实没有安装进程。
  # ⚠️ 不能简单 grep "playwright.*install"：本脚本自身命令行也含这两个词，
  #    会把自己判成安装进程。用独立脚本文件检测，避免嵌套引号出错。
  PCHECK=$(mktemp)
  cat > "$PCHECK" <<'PCHECK_EOF'
#!/bin/sh
# 只认「解释器 + -m playwright + install」的真实调用形态
for f in /proc/[0-9]*/cmdline; do
  [ -r "$f" ] || continue
  pid=$(basename "$(dirname "$f")")
  [ "$pid" = "$$" ] && continue
  cmd=$(tr '\0' ' ' < "$f" 2>/dev/null) || continue
  case "$cmd" in
    *python*-m*playwright*install*|*node*playwright*install*)
      echo "$cmd"; exit 0 ;;
  esac
done
exit 0
PCHECK_EOF

  if [ "$IN_CONTAINER" = "1" ]; then
    # 容器内：直接把脚本内容喂给 sh
    running=$(sh -s < "$PCHECK" 2>/dev/null | head -1)
  else
    # 宿主机：拷进容器再执行
    docker cp "$PCHECK" "$CONTAINER":/tmp/.pwcheck.$$ >/dev/null 2>&1
    running=$(docker exec "$CONTAINER" sh /tmp/.pwcheck.$$ 2>/dev/null | head -1)
    # 临时检测脚本：移入容器回收目录而非直接删除
    docker exec "$CONTAINER" sh -c \
      'mkdir -p /tmp/.trash && mv /tmp/.pwcheck.'"$$"' /tmp/.trash/ 2>/dev/null' || true
  fi
  # 宿主机临时文件同样移入回收而不是删除
  if [ -f "$PCHECK" ]; then
    TRASH_DIR="${TMPDIR:-/tmp}/.xixi-trash"
    mkdir -p "$TRASH_DIR" 2>/dev/null || true
    mv "$PCHECK" "$TRASH_DIR/$(basename "$PCHECK").$(date +%s)" 2>/dev/null || true
  fi

  if [ -n "$running" ]; then
    err "有 Playwright 安装进程正在运行，请等它结束再执行本脚本"
    dim "进程：$running"
    exit 1
  fi

  # 不删除，改名保留（遵循「先移入回收」原则）
  stamp=$(date +%s)
  run "mv /root/.cache/ms-playwright/__dirlock /root/.cache/ms-playwright/__dirlock.stale-$stamp 2>/dev/null" || true
  ok "已把残留锁改名为 __dirlock.stale-$stamp"
else
  ok "无残留锁"
fi

# ── 第 3 步：Chromium 浏览器 ──────────────────────────────────
step "3/5 检查 Chromium 浏览器"
has_chrome=$(run 'ls -d /root/.cache/ms-playwright/chromium-*  2>/dev/null | wc -l' 2>/dev/null | tr -d ' \n')
if [ "${has_chrome:-0}" -gt 0 ]; then
  ok "Chromium 已存在"
  run 'ls -d /root/.cache/ms-playwright/chromium-* 2>/dev/null | sed "s|.*/|     |"'
else
  warn "未安装，用国内镜像下载（约 115MB）…"
  if run "PLAYWRIGHT_DOWNLOAD_HOST='$PLAYWRIGHT_MIRROR' python3 -m playwright install chromium 2>&1 | tail -6"; then
    ok "Chromium 下载完成"
  else
    err "Chromium 下载失败"
    dim "可重试，或换镜像：PLAYWRIGHT_DOWNLOAD_HOST=$PLAYWRIGHT_MIRROR"
    exit 1
  fi
fi

# ── 第 4 步：系统依赖库 ───────────────────────────────────────
step "4/5 检查系统依赖库"

# 先看 ldd 有没有缺的
CHROME_BIN=$(run 'ls /root/.cache/ms-playwright/chromium-*/chrome-linux64/chrome 2>/dev/null | head -1' 2>/dev/null | tr -d '\r\n')
if [ -z "$CHROME_BIN" ]; then
  warn "找不到 chrome 可执行文件，跳过依赖检查"
elif ! run 'command -v ldd >/dev/null 2>&1'; then
  warn "容器内没有 ldd，跳过依赖检查"
else
  missing=$(run "ldd '$CHROME_BIN' 2>/dev/null | grep 'not found' | wc -l" 2>/dev/null | tr -d ' \n')
  if [ "${missing:-0}" -eq 0 ]; then
    ok "依赖库齐全"
  else
    warn "缺少 $missing 个库，开始安装…"
    # apt 索引可能是空的（容器刚重建），先 update
    if ! run 'apt-get update -qq 2>/dev/null'; then
      warn "apt-get update 失败，尝试继续"
    fi
    # 验证索引真的可用（曾出现下载成功但没写入的情况，需重试）
    pkg_total=$(run "apt-cache stats 2>/dev/null | awk '/Total package names/{print \$4}'" 2>/dev/null | tr -d ' \n')
    if [ "${pkg_total:-0}" -lt 10000 ]; then
      warn "包索引异常（只有 ${pkg_total:-0} 个包），重试 update…"
      run 'apt-get update -qq 2>/dev/null' || true
    fi

    if run "DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ${APT_PKGS[*]} 2>&1 | tail -5"; then
      # 再验一次
      still=$(run "ldd '$CHROME_BIN' 2>/dev/null | grep 'not found' | wc -l" 2>/dev/null | tr -d ' \n')
      if [ "${still:-0}" -eq 0 ]; then
        ok "系统库安装完成，依赖齐全"
      else
        warn "还有 $still 个库缺失"
        run "ldd '$CHROME_BIN' 2>/dev/null | grep 'not found'" || true
        dim "可能需要额外的库，请把上面缺失的库名反馈给作者"
      fi
    else
      err "系统库安装失败"
      dim "手动执行：docker exec $CONTAINER apt-get install -y ${APT_PKGS[*]}"
    fi
  fi
fi

# ── 第 5 步：真实截图验证 ────────────────────────────────────
step "5/5 实测截图"

TEST_PY='
import asyncio, sys
sys.path.insert(0, "/AstrBot/data/plugins/astrbot_plugin_bililive_info")
async def main():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("FAIL:playwright 包未安装"); return
    try:
        pw = await async_playwright().start()
        b = await pw.chromium.launch(args=["--no-sandbox","--disable-dev-shm-usage","--disable-gpu"])
        p = await b.new_page()
        await p.set_content("<h1 style=\"font-family:sans-serif\">ok</h1>")
        await p.screenshot()
        await b.close(); await pw.stop()
        print("OK")
    except Exception as e:
        print("FAIL:" + str(e).split(chr(10))[0][:160])
asyncio.run(main())
'
shot_result=$(run "python3 -c '$TEST_PY'" 2>&1 | tail -2)

if echo "$shot_result" | grep -q '^OK'; then
  ok "截图环境完全正常"
  echo
  echo "${C_OK}${C_B}═══ 修复完成，动态推送可以正常出图了 ═══${C_0}"
  echo
  exit 0
else
  err "截图仍然失败"
  msg=$(echo "$shot_result" | grep '^FAIL:' | sed 's/^FAIL://')
  [ -n "$msg" ] && dim "错误：$msg"
  echo
  echo "${C_WARN}排查建议：${C_0}"
  case "$msg" in
    *"No module named"*)     dim "→ 第一步没成功：docker exec $CONTAINER pip install playwright" ;;
    *"Executable doesn't exist"*|*executable*)
                             dim "→ 第二步没成功：PLAYWRIGHT_DOWNLOAD_HOST=$PLAYWRIGHT_MIRROR python3 -m playwright install chromium" ;;
    *"shared libraries"*|*libnspr4*|*libnss3*)
                             dim "→ 第三步没成功：docker exec $CONTAINER apt-get install -y ${APT_PKGS[*]}" ;;
    *)                       dim "→ 把上面的错误发给作者排查" ;;
  esac
  echo
  exit 1
fi
