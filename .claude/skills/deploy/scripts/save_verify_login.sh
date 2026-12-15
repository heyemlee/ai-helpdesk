#!/usr/bin/env bash
# 把核验账号的登录名和密码存进主检出的 deploy/secrets/verify/staff_login.json（gitignore、0600），
# 给 verify.sh 登录用。在你自己的终端里跑：密码不回显，不进命令行和环境变量，这个脚本不打印它。
# 账号先在控制台的「员工账号管理」里建好，只给员工角色。改了密码就重跑一次。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# 和 verify.sh 一样：从 worktree 里跑也写进主检出
ROOT="${ROOT:-$(git -C "$SCRIPT_DIR" worktree list --porcelain 2>/dev/null | sed -n '1s/^worktree //p')}"
ROOT="${ROOT:-$(cd "$SCRIPT_DIR/../../../.." && pwd)}"
VERIFY_LOGIN_FILE="${VERIFY_LOGIN_FILE:-$ROOT/deploy/secrets/verify/staff_login.json}"

# 只接受终端里手打：密码不能从管道、文件或别的程序传进来
if [ ! -t 0 ] || [ ! -t 1 ]; then
    echo "要在终端里直接跑，不接受管道或重定向" >&2
    exit 1
fi

exec python3 -I -c '
import getpass, json, os, sys

path = sys.argv[1]
default = "deploy-verify"
login = input("核验账号的登录名 [%s]: " % default).strip().lower() or default
if not 3 <= len(login) <= 80:
    sys.exit("登录名要 3 到 80 个字符，什么都没写")
password = getpass.getpass("密码（不回显）: ")
if not password or len(password) > 128:
    sys.exit("密码要 1 到 128 个字符，什么都没写")
if getpass.getpass("再输一遍: ") != password:
    sys.exit("两次不一样，什么都没写")

directory = os.path.dirname(path)
os.makedirs(directory, mode=0o700, exist_ok=True)
os.chmod(directory, 0o700)
temporary = path + ".tmp"
try:
    os.unlink(temporary)
except FileNotFoundError:
    pass
# 先写临时文件（一开始就是 0600），写完再换过去，不会留下半个文件
descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
    os.fchmod(handle.fileno(), 0o600)
    json.dump({"login": login, "password": password}, handle)
    handle.flush()
    os.fsync(handle.fileno())
os.replace(temporary, path)
print("已写入 %s（0600）。跑一次 verify.sh，看核验账号能不能登上" % path)
' "$VERIFY_LOGIN_FILE"
