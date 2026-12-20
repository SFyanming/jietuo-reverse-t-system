#!/usr/bin/env bash
# 两个功能拆成两个独立页面 —— 一键部署（2026-11-09 晚）
# 用法：bash jietuo_dt_system/deploy_split_pages.sh
#
# 结构变化：
#   /jietuo/          → 我要解套（index.html，只有解套）
#   /jietuo/t.html    → 我要做T赚钱（t.html，只有做T；由 build_pages.py 从 index.html 生成）
# 后端变化：watch.state(uid, mode) 按页过滤；/api/watch/add 冲突保护；/t.html 路由
# 战法内核 engine/signal_engine.py 不动（应保持 fbf29dbf…）
set -e
cd "$(dirname "$0")"

DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "== 0/5 本地先重建 t.html（保证与 index.html 同步）=="
/usr/bin/python3 build_pages.py

echo "== 1/5 服务器端备份 =="
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/static && cp watch.py server.py $BAK/ && cp static/index.html static/t.html static/guide_t.html $BAK/static/ && echo backup-ok:$BAK"

echo "== 2/5 上传 5 个文件（经 /tmp 中转）=="
cp watch.py server.py /tmp/
cp static/index.html static/t.html static/guide_t.html /tmp/
expect /tmp/jtscp_up.exp /tmp/watch.py $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/server.py $DST/server.py
expect /tmp/jtscp_up.exp /tmp/index.html $DST/static/index.html
expect /tmp/jtscp_up.exp /tmp/t.html $DST/static/t.html
expect /tmp/jtscp_up.exp /tmp/guide_t.html $DST/static/guide_t.html

echo "== 3/5 重启（按 8905 端口 + cwd 精确停启）=="
expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"

echo "== 4/5 公网取页校验（不用 ssh md5sum，避免触发审批）=="
sleep 3
for p in "" "t.html" "guide_t.html"; do
  curl -s -o /dev/null -w "线上 /jietuo/$p → %{http_code}\n" -m 20 "https://saidao.yanming.site/jietuo/$p"
done
curl -s -m 20 https://saidao.yanming.site/jietuo/index.html -o /tmp/up_index.html
curl -s -m 20 https://saidao.yanming.site/jietuo/t.html     -o /tmp/up_t.html
curl -s -m 20 https://saidao.yanming.site/jietuo/guide_t.html -o /tmp/up_guide.html
echo "-- 线上 vs 本地 md5（最后一项是页面身份常量）--"
echo "index : $(md5 -q /tmp/up_index.html)  vs  $(md5 -q static/index.html)"
echo "t     : $(md5 -q /tmp/up_t.html)  vs  $(md5 -q static/t.html)"
echo "guide : $(md5 -q /tmp/up_guide.html)  vs  $(md5 -q static/guide_t.html)"
echo "-- 线上页面身份 --"
grep -o "const MODE='[a-z]*'" /tmp/up_index.html /tmp/up_t.html

echo "== 5/5 接口行为校验 =="
U=check$(date +%s)
curl -s -X POST https://saidao.yanming.site/jietuo/api/watch/add \
  -H 'Content-Type: application/json' -d "{\"uid\":\"$U\",\"code\":\"600519\",\"mode\":\"jietuo\"}" -o /dev/null -w "add jietuo %{http_code}\n"
curl -s -X POST https://saidao.yanming.site/jietuo/api/watch/add \
  -H 'Content-Type: application/json' -d "{\"uid\":\"$U\",\"code\":\"000001\",\"mode\":\"profit\"}" -o /dev/null -w "add profit %{http_code}\n"
echo "-- 解套页视角（应只有 600519）--"
curl -s "https://saidao.yanming.site/jietuo/api/watch/list?uid=$U&mode=jietuo" | /usr/bin/python3 -c "import json,sys;d=json.load(sys.stdin);print([ (i['code'],i['mode']) for i in d['items']])"
echo "-- 做T页视角（应只有 000001）--"
curl -s "https://saidao.yanming.site/jietuo/api/watch/list?uid=$U&mode=profit" | /usr/bin/python3 -c "import json,sys;d=json.load(sys.stdin);print([ (i['code'],i['mode']) for i in d['items']])"
echo "（测试池 $U 稍后请清理）"
