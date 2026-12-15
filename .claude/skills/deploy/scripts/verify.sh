#!/usr/bin/env bash
# 核对生产，不调模型，随时可以跑。任一项不对就退出 1；没有不对、但有要登录的项跳过了，退出 2（没验全）。
# 要 Docker 和本机端口，沙箱外跑。
# 除了核验账号的一次登录和一次登出（员工库里多两条审计、记一次登录次数、账号的 auth_version 加一，
# 会话那一行登出时删掉），不写任何东西。
#
# 最要紧的是第一项：:80 必须转到客户实例。2026-10-18 重建后端时两个容器的 IP 对调，
# 80 有约 98 秒转到了员工实例（没有 API key、能查订单）。那段时间 /health 照样返回 ok，
# 只有比对实例名才看得出来。
#
# 员工实例和控制台的 /api、/sql-api 从 2026-11-09 起要员工登录，登录这一层在员工实例的最外面。
# 员工实例的配置、控制台通到哪里、/sql-api 的响应，这几项要用专门做核验的员工账号登录了才看得到（账号
# 和密码文件怎么建见 SKILL.md）。没建这个账号时它们打 skip，整个退出 2：不算失败，但没验全。用户同意这次
# 不验这几项时设 VERIFY_ALLOW_SKIP=1，才按通过算、退出 0。建了却没登上算失败。登出会作废这个账号的所有会话，
# 所以别同时跑两个。Host 白名单、跨站和 CORS 这几层不用会话，探的是不过登录的 /livez。
#
# SQL Agent 不发布宿主机端口，它的探针在它自己的容器里跑。"客户实例连不到它"用一个挂在客户实例
# 网络上的一次性容器来试（用客户实例的镜像，跑完就删），不进客户实例的容器。
#
# 这里核对的是**直连** SQL Agent 这一条。经员工实例间接委派那条路还开着：员工实例没开 Key，又和
# 客户实例同在 ai-helpdesk-network（Docker Desktop 上还有 host.docker.internal:8080 和 :5174）。
# 合仓设计 §3.3 写明了这次不堵，要堵就给员工实例设 AI_HELPDESK_API_KEY 和 AI_HELPDESK_PROTECT_CHAT。
# 下面会打一行 note 说它还开着，不算失败。
set -uo pipefail
umask 077

EDGE="${EDGE:-http://127.0.0.1:80}"
STAFF="${STAFF:-http://127.0.0.1:8080}"
CUSTOMER="${CUSTOMER:-http://127.0.0.1:8081}"
CONSOLE="${CONSOLE:-http://127.0.0.1:5174}"
# compose 项目名就是仓库目录名 ai-helpdesk，网络名是 <项目>_<网络>
CUSTOMER_NET="${CUSTOMER_NET:-ai-helpdesk_ai-helpdesk-network}"
SQL_NET="${SQL_NET:-ai-helpdesk_sql-net}"
# 生产用的密钥文件都在主检出的 deploy/secrets/ 下（gitignore）。脚本从 worktree 里跑也读主检出的
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="${ROOT:-$(git -C "$SCRIPT_DIR" worktree list --porcelain 2>/dev/null | sed -n '1s/^worktree //p')}"
ROOT="${ROOT:-$(cd "$SCRIPT_DIR/../../../.." && pwd)}"
# 员工实例做管理操作用的 SQL Agent Key（caller console）。这里只拿它查有没有漏到浏览器拿得到的地方
CONSOLE_KEY_FILE="${CONSOLE_KEY_FILE:-$ROOT/deploy/secrets/console/sql_agent_key}"
# 核验账号的登录名和密码，save_verify_login.sh 写的（0600）
VERIFY_LOGIN_FILE="${VERIFY_LOGIN_FILE:-$ROOT/deploy/secrets/verify/staff_login.json}"
# 登录请求的 Origin 要和员工实例的 AI_HELPDESK_PUBLIC_ORIGIN 一样。不给就从员工实例的容器里只读这一个变量
STAFF_ORIGIN="${STAFF_ORIGIN:-}"
# 设成 1：要登录的几项跳过时也按通过算（退出 0 而不是 2）。只在用户同意这次不验这几项时用
VERIFY_ALLOW_SKIP="${VERIFY_ALLOW_SKIP:-}"

FAILED=0
SKIPPED=0
ok() { printf '  ok    %s\n' "$1"; }
bad() { printf '  FAIL  %s\n' "$1"; FAILED=1; }
skip() { printf '  skip  %s\n' "$1"; SKIPPED=$((SKIPPED + 1)); }
note() { printf '  note  %s\n' "$1"; }

IS_CUSTOMER='.status == "ok" and .event_log.instance == "customer" and .event_log.mode == "full"
    and .event_log.read == false and .event_log.dropped == 0 and .event_log.retention.body_days == 14
    and .tool_loop.enabled == false and .memory.cross_session == false
    and .capabilities.business_data == false'
IS_STAFF='.status == "ok" and .event_log.instance == "staff" and .event_log.mode == "full"
    and .event_log.read == true and .event_log.dropped == 0
    and .tool_loop.enabled == true and .memory.cross_session == true
    and .capabilities.business_data == true'
SUMMARY='{status, instance: .event_log.instance, mode: .event_log.mode, read: .event_log.read,
    dropped: .event_log.dropped, body_days: .event_log.retention.body_days,
    tool_loop: .tool_loop.enabled, cross_session: .memory.cross_session,
    business_data: .capabilities.business_data}'

# 第四个参数起原样交给 curl（比如 -K "$SESSION_RC" 带上会话）
check_health() {
    local name="$1" url="$2" want="$3" body summary
    shift 3
    body="$(curl -s -m 5 "$@" "$url/health")"
    if printf '%s' "$body" | jq -e "$want" >/dev/null 2>&1; then
        ok "$name"
    else
        summary="$(printf '%s' "$body" | jq -c "$SUMMARY" 2>/dev/null)"
        bad "$name: ${summary:-没有返回 JSON}"
    fi
}

check_code() {
    local url="$1" want="$2" code
    code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$url")"
    if [ "$code" = "$want" ]; then
        ok "$url → $code"
    else
        bad "$url → $code，应该是 $want"
    fi
}

# 带上额外的请求头请求一次（第三个参数起原样交给 curl），看状态码
check_code_with() {
    local desc="$1" want="$2" code
    shift 2
    code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$@")"
    if [ "$code" = "$want" ]; then
        ok "$desc → $code"
    else
        bad "$desc → $code，应该是 $want"
    fi
}

# 光看 404 不够：/turns/x 这样的路径漏到后端也回 404（查无此轮）。
# nginx 自己回的是 HTML，后端回的是 JSON，要看是谁回的
check_blocked() {
    local url="$1" result
    result="$(curl -s -m 5 -o /dev/null -w '%{http_code} %{content_type}' "$url")"
    case "$result" in
        "404 text/html"*) ok "$url 被 nginx 挡住" ;;
        *) bad "$url → $result，应该是 nginx 自己回的 404" ;;
    esac
}

# 在 SQL Agent 自己的容器里请求它自己，打印"状态码 响应体"
sql_agent_get() {
    docker exec ai-helpdesk-sql-agent python -c '
import sys, urllib.error, urllib.request
try:
    response = urllib.request.urlopen("http://127.0.0.1:8000" + sys.argv[1], timeout=5)
    print(response.status, response.read().decode())
except urllib.error.HTTPError as error:
    print(error.code, error.read().decode())
' "$1" 2>/dev/null
}

# 员工实例手里的两把 SQL Agent Key 各问一次 /whoami（不查库、不调模型），只打印 SQL Agent 认出的身份：
# {"read": {caller, is_admin}, "admin": {caller, is_admin}}，问不成的是 {"error": ...}。
# Key 在员工实例的容器里读、在容器里用，不出容器、不打印。读法和网关一样（backend/app/api/staff_sql.py）
staff_key_identities() {
    docker exec ai-helpdesk-app python -I -c '
import json, os, urllib.error, urllib.request
base = os.environ.get("SQL_AGENT_URL", "http://sql-agent:8000").rstrip("/")
def who(key):
    if not key:
        return {"error": "not configured"}
    request = urllib.request.Request(base + "/whoami", headers={"X-API-Key": key})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            identity = json.load(response).get("identity") or {}
    except urllib.error.HTTPError as error:
        return {"error": "HTTP %d" % error.code}
    except Exception as error:
        return {"error": type(error).__name__}
    return {"caller": identity.get("caller"), "is_admin": identity.get("is_admin")}
path = os.environ.get("SQL_AGENT_ADMIN_API_KEY_FILE", "")
try:
    admin = open(path).read().strip() if path else ""
except OSError:
    admin = ""
print(json.dumps({"read": who(os.environ.get("SQL_AGENT_API_KEY", "").strip()), "admin": who(admin)}))
' 2>/dev/null
}

# 把 stdin 送进员工实例的容器，和网关自己读到的两把 Key 比对（读法和 staff_sql.py 的 service_key 一样）。
# Key 不出容器，这边只拿到每把在不在，和容器读到了多少字节
staff_keys_in() {
    docker exec -i ai-helpdesk-app python -I -c '
import json, os, sys
data = sys.stdin.buffer.read()
def state(key):
    if not key:
        return "not configured"
    return "present" if key.encode() in data else "absent"
path = os.environ.get("SQL_AGENT_ADMIN_API_KEY_FILE", "")
try:
    admin = open(path).read().strip() if path else ""
except OSError:
    admin = ""
print(json.dumps({"read": state(os.environ.get("SQL_AGENT_API_KEY", "").strip()), "admin": state(admin),
                  "scanned": len(data)}))
' 2>/dev/null
}

check_identity() {
    local desc="$1" got="$2" want="$3"
    if printf '%s' "$got" | jq -e "$want" >/dev/null 2>&1; then
        ok "$desc"
    else
        bad "$desc → ${got:-没拿到结果}"
    fi
}

# 容器挂在哪些网络上（空格分隔、排好序）
networks_of() {
    docker inspect --format '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' "$1" 2>/dev/null |
        tr ' ' '\n' | sed '/^$/d' | sort | tr '\n' ' ' | sed 's/ $//'
}

# 核验账号的会话。令牌只放在这个 0700 的临时目录里的 curl 配置文件里（-K 读），不进变量、命令行和输出。
# 退出时（包括中途 Ctrl-C）先登出再删掉
WORK="$(mktemp -d "${TMPDIR:-/tmp}/aihd-verify.XXXXXX")" || exit 1
SESSION_RC="$WORK/session.curlrc"
SESSION=none   # none：没有核验账号文件；ok：登上了；failed：有文件但没登上
ACTOR_ID=""
ACTOR_ROLES="[]"

post_logout() {
    curl -s -m 10 -o /dev/null -w '%{http_code}' -K "$SESSION_RC" -H "Origin: $STAFF_ORIGIN" -X POST "$STAFF/auth/logout"
}
cleanup() {
    if [ -f "$SESSION_RC" ]; then post_logout >/dev/null; fi
    rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# 把账号文件原样当登录请求体发出去：密码不进变量、不进命令行、不打印。
# Set-Cookie 里的会话令牌和响应里的 CSRF 令牌直接写进 $SESSION_RC
session_login() {
    local code mode why roles
    if [ ! -e "$VERIFY_LOGIN_FILE" ]; then
        note "没有 $VERIFY_LOGIN_FILE，要登录的几项会跳过（建核验账号见 SKILL.md）"
        return
    fi
    SESSION=failed
    mode="$(stat -f '%Lp' "$VERIFY_LOGIN_FILE" 2>/dev/null)" || mode="$(stat -c '%a' "$VERIFY_LOGIN_FILE" 2>/dev/null)"
    if ! [[ "$mode" =~ ^[0-7]+$ ]] || (( 8#$mode & 8#077 )); then
        bad "$VERIFY_LOGIN_FILE 的权限是 ${mode:-读不到}，只能你自己读写（chmod 600）"
        return
    fi
    if [ -z "$STAFF_ORIGIN" ]; then
        STAFF_ORIGIN="$(docker exec ai-helpdesk-app printenv AI_HELPDESK_PUBLIC_ORIGIN 2>/dev/null)"
    fi
    if [ -z "$STAFF_ORIGIN" ]; then
        bad "读不到员工实例的 AI_HELPDESK_PUBLIC_ORIGIN，登录请求的 Origin 要和它一样"
        return
    fi
    code="$(curl -s -m 10 -o "$WORK/login.json" -D "$WORK/login.headers" -w '%{http_code}' \
        -H 'Content-Type: application/json' -H "Origin: $STAFF_ORIGIN" \
        --data-binary @"$VERIFY_LOGIN_FILE" "$STAFF/auth/login")"
    if [ "$code" != 200 ]; then
        rm -f "$WORK/login.headers" "$WORK/login.json"
        # 只打固定的说明，不打服务端回的内容
        case "$code" in
            401) why="账号或密码不对，或者账号停用了" ;;
            403) why="Origin 和 AI_HELPDESK_PUBLIC_ORIGIN 对不上，或者生产环境下密码短于 14 位" ;;
            415|422) why="账号文件的格式不对，重跑 save_verify_login.sh" ;;
            429) why="这个账号一分钟内登录太多次，过一分钟再跑" ;;
            000) why="连不上员工实例" ;;
            *) why="" ;;
        esac
        bad "核验账号登录 → ${code}${why:+：$why}"
        return
    fi
    # Set-Cookie: helpdesk_session=<令牌>; HttpOnly; ...（origin 是 https 时名字带 __Host- 前缀）
    awk 'tolower($1) == "set-cookie:" {
            pair = $2; sub(/;.*/, "", pair); sub(/\r$/, "", pair)
            eq = index(pair, "=")
            name = substr(pair, 1, eq - 1); value = substr(pair, eq + 1)
            if (name ~ /^(__Host-)?helpdesk_session$/ && value ~ /^[A-Za-z0-9_-]+$/) {
                printf "header = \"Cookie: %s=%s\"\n", name, value
                exit
            }
        }' "$WORK/login.headers" > "$SESSION_RC"
    rm -f "$WORK/login.headers"
    jq -r 'select((.csrf_token | type) == "string" and (.csrf_token | test("^[0-9a-f]+$")))
        | "header = \"X-CSRF-Token: \(.csrf_token)\""' "$WORK/login.json" >> "$SESSION_RC" 2>/dev/null
    ACTOR_ID="$(jq -r '.actor.actor_id // empty' "$WORK/login.json" 2>/dev/null)"
    ACTOR_ROLES="$(jq -c '.actor.roles // []' "$WORK/login.json" 2>/dev/null)"
    rm -f "$WORK/login.json"
    if [ "$(grep -c '^header = ' "$SESSION_RC")" != 2 ]; then
        rm -f "$SESSION_RC"
        bad "核验账号登录：响应里缺会话 Cookie 或 CSRF 令牌"
        return
    fi
    if [ -z "$ACTOR_ID" ]; then
        bad "核验账号登录：响应里没有员工身份"   # 会话文件留着，退出时照样登出
        return
    fi
    SESSION=ok
    roles="$(printf '%s' "$ACTOR_ROLES" | jq -r 'join("、")' 2>/dev/null)"
    ok "核验账号登录（角色：${roles:-无}）"
    if [ "$ACTOR_ROLES" != '["employee"]' ]; then
        note "核验账号只要员工角色就够了，现在是 ${roles:-无}"
    fi
}

session_logout() {
    local code
    [ -f "$SESSION_RC" ] || return 0
    code="$(post_logout)"
    rm -f "$SESSION_RC"
    if [ "$code" = 200 ]; then
        ok "核验账号登出（这个账号的会话都作废了）"
    else
        bad "核验账号登出 → ${code}，会话要等 30 分钟没动静才失效"
    fi
}

# 要会话的检查：没建核验账号时跳过，建了却没登上算失败
need_session() {
    case "$SESSION" in
        ok) return 0 ;;
        none) skip "$1：要登录（没有核验账号）" ;;
        *) bad "$1：没有会话（核验账号没登上，见上面）" ;;
    esac
    return 1
}

echo "入口 :80（客户唯一的入口）"
check_health ":80 转到客户实例，配置对得上" "$EDGE" "$IS_CUSTOMER"
# nginx 白名单只放行 /chat、/chat/stream、/runs/<id> 和 /health。GET /chat 回 405 说明路由通到了后端
check_code "$EDGE/chat" 405
for route in / /docs /tickets /knowledge/stats /turns/x /conversations/x; do
    check_blocked "$EDGE$route"
done

echo "核验账号"
session_login

echo "实例"
if need_session "员工实例配置对得上"; then
    check_health "员工实例配置对得上" "$STAFF" "$IS_STAFF" -K "$SESSION_RC"
fi
check_health "客户实例配置对得上" "$CUSTOMER" "$IS_CUSTOMER"
# 登录这一层在员工实例的最外面（backend/app/core/staff_auth.py）：不带会话的请求一律 401
check_code_with "员工实例：不带会话的 /health" 401 "$STAFF/health"
# 员工实例只给本机用（backend/app/core/browser_guard.py）：员工的浏览器打开的别的网站，
# 借它发来的请求要被拒，跨站也读不到响应（不发 CORS 头）。这几层在登录里面，探 /health 只会拿到
# 登录回的 401，白名单关了也是 401，什么都验不到；/livez 不过登录，照样经过这几层
check_code_with "员工实例：Host 不是本机的请求" 421 -H 'Host: rebind.example' "$STAFF/livez"
check_code_with "员工实例：标明跨站的请求" 403 -H 'Sec-Fetch-Site: cross-site' "$STAFF/livez"
# 只看"没有 CORS 头"不够：连不上、超时、502 也都没有这个头。先要拿到 200，才算验到了
response="$(curl -s -m 5 -o /dev/null -D - -w '%{http_code}' -H 'Origin: https://evil.example' "$STAFF/livez")"
code="${response##*$'\n'}"
if [ "$code" != 200 ]; then
    bad "带别的网站 Origin 的 $STAFF/livez → ${code:-没有响应}，应该是 200，CORS 没验到"
elif printf '%s' "$response" | grep -qi '^access-control-allow-origin'; then
    bad "员工实例给别的网站发了 CORS 头：跨站读得到响应"
else
    ok "员工实例不给别的网站发 CORS 头"
fi

echo "控制台"
check_code "$CONSOLE/" 200
if need_session "控制台的 /api 通到员工实例"; then
    check_health "控制台的 /api 通到员工实例" "$CONSOLE/api" '.status == "ok" and .event_log.instance == "staff"' -K "$SESSION_RC"
fi
# 控制台的 nginx 把浏览器的 Sec-Fetch-Site 原样转给员工实例，经 /api/ 绕过来的跨站请求一样被拒
check_code_with "控制台的 /api：标明跨站的请求" 403 -H 'Sec-Fetch-Site: cross-site' "$CONSOLE/api/livez"
# 数据页面：/sql-api/ 由控制台的 nginx 转给员工实例的数据网关（backend/app/api/staff_sql.py）。网关先认
# 员工会话，再在服务端带上员工实例的 SQL Agent Key 去问；浏览器和前端容器里都没有 Key。whoami 不查业务库、
# 不调模型：identity 由网关按登录的员工改写（caller 是 employee-console），service 是 SQL Agent 自己回的，
# 拿到了就说明 SQL Agent 收下了网关带的 Key。
# 请求要带控制台自己的头（X-Console-Request: 1），和页面一样；不带的、标明跨站的、Host 不是本机的都该被拒
CONSOLE_HEADER='X-Console-Request: 1'
check_code_with "控制台的 /sql-api：不带会话的请求" 401 -H "$CONSOLE_HEADER" "$CONSOLE/sql-api/whoami"
if need_session "控制台的 /sql-api 认出登录的员工"; then
    whoami="$(curl -s -m 10 -K "$SESSION_RC" -H "$CONSOLE_HEADER" "$CONSOLE/sql-api/whoami")"
    if printf '%s' "$whoami" | jq -e --arg actor "$ACTOR_ID" --argjson roles "$ACTOR_ROLES" '
            .identity.caller == "employee-console" and .identity.user_id == $actor
            and .identity.is_admin == ($roles | any(. == "admin"))
            and .service.auth_mode == "api_key"' >/dev/null 2>&1; then
        ok "控制台的 /sql-api 认出登录的员工，SQL Agent 收下了员工实例带的 Key"
    else
        bad "控制台的 /sql-api/whoami → $(printf '%s' "$whoami" | jq -c '{caller: .identity.caller, is_admin: .identity.is_admin, auth_mode: .service.auth_mode, detail}' 2>/dev/null || printf '%s' "$whoami" | head -c 160)"
    fi
fi
# 跨站请求（CSRF）和 DNS 重绑定：这几种在进员工实例之前就该被控制台的 nginx 拒掉
check_code "$CONSOLE/sql-api/whoami" 403
code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H "$CONSOLE_HEADER" -H 'Sec-Fetch-Site: cross-site' "$CONSOLE/sql-api/whoami")"
if [ "$code" = 403 ]; then ok "标明跨站的 /sql-api 请求 → 403"; else bad "标明跨站的 /sql-api 请求 → $code，应该是 403"; fi
code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H "$CONSOLE_HEADER" -H 'Host: rebind.example' "$CONSOLE/sql-api/whoami")"
if [ "$code" = 421 ]; then ok "Host 不是本机的请求 → 421"; else bad "Host 不是本机的请求 → $code，应该是 421"; fi
# 管理用的那把 Key 从 deploy/secrets/console/ 挂进员工实例，前端容器里没有。页面、JS 包和 /sql-api 的
# 响应（头和正文）里都不能有它。拿 Key 文件当 grep 的模式（-f），不进命令行、不打印
if [ -s "$CONSOLE_KEY_FILE" ]; then
    # 模式里不能有空行：空模式匹配一切，会报"泄露"
    key_pattern() { grep -v '^[[:space:]]*$' "$CONSOLE_KEY_FILE"; }
    # grep -q 一匹配就退出，curl 后面写不进管道会报错，pipefail 会把"找到了"算成没找到，
    # 所以不看 curl 的退出码
    has_key() { { "$@" || true; } | grep -qF -f <(key_pattern); }
    leaked=0
    page="$(curl -s -m 5 "$CONSOLE/")"
    for asset in / $(printf '%s' "$page" | grep -oE '/assets/[A-Za-z0-9._-]+\.(js|css)' | sort -u); do
        if has_key curl -s -m 10 "$CONSOLE$asset"; then leaked=1; fi
    done
    if [ "$leaked" = 0 ]; then
        ok "页面和 JS 包里都没有管理用的 SQL Agent Key"
    else
        bad "管理用的 SQL Agent Key 出现在了页面或 JS 包里"
    fi
else
    bad "缺 $CONSOLE_KEY_FILE（员工实例做管理操作用的 SQL Agent Key）"
fi
# 网关替员工去问 SQL Agent 时带着自己的 Key，要看这把 Key 没跟着响应回来。whoami 是读数据的路由，
# 网关带的是读数据用的那把（SQL_AGENT_API_KEY）；管理用的只有 admin 路由才读，员工账号也调不了，
# 所以两把都比对。要带会话：不带会话只有登录那一层回的 401，查了等于没查。也要先拿到 200
if need_session "/sql-api 的响应里没有员工实例的 SQL Agent Key"; then
    code="$(curl -s -m 10 -D "$WORK/whoami.headers" -o "$WORK/whoami.body" -w '%{http_code}' \
        -K "$SESSION_RC" -H "$CONSOLE_HEADER" "$CONSOLE/sql-api/whoami")"
    if [ "$code" != 200 ] || [ ! -s "$WORK/whoami.body" ]; then
        bad "/sql-api/whoami → ${code}，没拿到响应，Key 泄露没验到"
    else
        found="$(cat "$WORK/whoami.headers" "$WORK/whoami.body" | staff_keys_in)"
        if printf '%s' "$found" | jq -e '.read == "present" or .admin == "present"' >/dev/null 2>&1; then
            leaked_keys="$(printf '%s' "$found" | jq -r '[(select(.read == "present") | "读数据用的"), (select(.admin == "present") | "管理用的")] | join("、")')"
            bad "员工实例的 SQL Agent Key 出现在了 /sql-api 的响应里（${leaked_keys}）"
        elif printf '%s' "$found" | jq -e '.read == "absent" and .admin == "absent" and .scanned > 0' >/dev/null 2>&1; then
            ok "/sql-api 的响应里没有员工实例的 SQL Agent Key（读数据用的、管理用的都比对过）"
        else
            bad "/sql-api 响应的 Key 比对没跑成：${found:-员工实例的容器里没跑起来}"
        fi
    fi
    rm -f "$WORK/whoami.headers" "$WORK/whoami.body"
fi
session_logout

echo "SQL Agent"
readyz="$(sql_agent_get /readyz)"
if [ "${readyz%% *}" = 200 ] && printf '%s' "${readyz#* }" | jq -e '.ready == true and .checks.auth_mode == "api_key"' >/dev/null 2>&1; then
    ok "/readyz 就绪，鉴权是 api_key"
else
    bad "/readyz → ${readyz:-没有响应}"
fi
history="$(sql_agent_get /history)"
if [ "${history%% *}" = 401 ]; then
    ok "不带 Key 的 /history → 401"
else
    bad "不带 Key 的 /history → ${history%% *}，应该是 401"
fi
# 委派和数据页面读数据用 SQL_AGENT_API_KEY，不该是管理员；数据页面的管理操作用
# SQL_AGENT_ADMIN_API_KEY_FILE 那一把，应是 console 管理员。换 Key、从备份恢复之后最容易对不上
keys="$(staff_key_identities)"
check_identity "员工实例委派和读数据用的 Key：SQL Agent 认出是 ai-helpdesk，不是管理员" \
    "$(printf '%s' "$keys" | jq -c '.read' 2>/dev/null)" '.caller == "ai-helpdesk" and .is_admin == false'
check_identity "员工实例做管理操作用的 Key：SQL Agent 认出是 console 管理员" \
    "$(printf '%s' "$keys" | jq -c '.admin' 2>/dev/null)" '.caller == "console" and .is_admin == true'

echo "网络隔离"
published="$(docker inspect --format '{{json .HostConfig.PortBindings}}' ai-helpdesk-sql-agent 2>/dev/null)"
case "$published" in
    "{}"|"null") ok "SQL Agent 没有发布宿主机端口" ;;
    *) bad "SQL Agent 发布了宿主机端口：${published:-容器不存在}" ;;
esac
want_networks() {
    local container="$1" want="$2" got
    got="$(networks_of "$container")"
    if [ "$got" = "$want" ]; then
        ok "$container 只在 $want"
    else
        bad "$container 在 ${got:-（容器不存在）}，应该只在 $want"
    fi
}
want_networks ai-helpdesk-sql-agent "$SQL_NET"
want_networks ai-helpdesk-frontend "$SQL_NET"
for container in ai-helpdesk-customer ai-helpdesk-nginx ai-helpdesk-postgres; do
    want_networks "$container" "$CUSTOMER_NET"
done
# 对照：同一个探针站在 sql-net 上要连得通，不然下面"连不到"什么也说明不了
code="$(docker run --rm --network "$SQL_NET" --entrypoint curl ai-helpdesk-ai-helpdesk-customer:latest \
    -s -m 3 -o /dev/null -w '%{http_code}' http://sql-agent:8000/health 2>/dev/null)"
if [ "$code" = 200 ]; then
    ok "对照：sql-net 上连得到 sql-agent:8000"
else
    bad "对照：sql-net 上 sql-agent:8000/health → ${code}，应该是 200"
fi
# 站在客户实例的网络上连：服务名应当解析不到，宿主机的 8000 上也应当什么都没有
# （发布过端口、或者旧进程还在跑，都会从 host.docker.internal 连得上）
for url in http://sql-agent:8000/health http://host.docker.internal:8000/health; do
    code="$(docker run --rm --network "$CUSTOMER_NET" --entrypoint curl ai-helpdesk-ai-helpdesk-customer:latest \
        -s -m 3 -o /dev/null -w '%{http_code}' "$url" 2>/dev/null)"
    if [ "$code" = 000 ]; then
        ok "客户实例的网络上连不到 $url"
    else
        bad "客户实例的网络上 $url → $code"
    fi
done
# 已知还开着的间接路径（见开头），只提示
code="$(docker run --rm --network "$CUSTOMER_NET" --entrypoint curl ai-helpdesk-ai-helpdesk-customer:latest \
    -s -m 3 -o /dev/null -w '%{http_code}' http://ai-helpdesk:8000/health 2>/dev/null)"
if [ "$code" != 000 ]; then
    note "客户实例的网络上连得到员工实例（ai-helpdesk:8000 → $code）：经它间接委派这条路这次不堵"
fi

echo "容器"
for container in ai-helpdesk-app ai-helpdesk-customer ai-helpdesk-frontend ai-helpdesk-nginx ai-helpdesk-sql-agent; do
    health="$(docker inspect --format '{{.State.Health.Status}}' "$container" 2>/dev/null)"
    image="$(docker inspect --format '{{slice .Image 7 19}}' "$container" 2>/dev/null)"
    release="$(docker inspect --format '{{json .Config.Env}}' "$container" 2>/dev/null |
        jq -r '[.[] | select(startswith("AI_HELPDESK_RELEASE=") or startswith("AI_SQL_RELEASE="))
            | sub("^[A-Z_]+=" ; "")] | first // "-"')"
    if [ "$health" = healthy ]; then
        ok "$container  镜像 $image  版本 $release"
    else
        bad "$container  状态 ${health:-不存在}"
    fi
done

if [ "$FAILED" = 1 ]; then
    printf '\n有项目不对\n'
    exit 1
fi
if [ "$SKIPPED" -gt 0 ]; then
    printf '\n没有不对的，但有 %d 项要登录、没验到（没有核验账号，见上面的 skip）\n' "$SKIPPED"
    # 没验全和失败分开：退出 2，只看退出码的人也不会把它当成通过
    if [ "$VERIFY_ALLOW_SKIP" = 1 ]; then
        printf '设了 VERIFY_ALLOW_SKIP=1，按通过算\n'
        exit 0
    fi
    printf '退出码 2：没验全。建好核验账号再跑，或者用户同意这次不验时设 VERIFY_ALLOW_SKIP=1\n'
    exit 2
fi
printf '\n全部通过\n'
