# GitHub 上传 / 更新指南

仓库：`https://github.com/SFYanming/jietuo-reverse-t-system`（**私有**）
本地仓库目录：`/Users/yuannichunguangmingmei/WorkBuddy/2026-10-16-10-48-08/github_repo`

---

## 一、第一次使用：在 GitHub 网页建空仓库

1. 打开 https://github.com/new ，登录 `SFYanming` 账号。
2. Repository name 填：`jietuo-reverse-t-system`
3. 勾选 **Private**（私有）—— 源码和服务器地址不对外。
4. **不要**勾选 "Add a README" / ".gitignore" / license（本地已准备好，避免冲突）。
5. 点 **Create repository**。

> 私有仓库匿名访问返回 404 是正常的，说明私有生效。

---

## 二、生成 GitHub Token（一次性）

1. 打开 https://github.com/settings/tokens
2. **Generate new token → Classic**
3. Note 随便填（如 `jietuo-push`），Expiration 建议 **No expiration**。
4. 权限只勾 **repo**（仓库读写）一项即可。
5. 点 Generate，**复制那串 ghp_ 开头的 token**（只显示一次）。

> Token 相当于密码，别发聊天、别截图。一旦泄露去同页 Revoke 后重建。

---

## 三、推送（以后每次更新都这样做）

双击 `一键推送_GitHub.command`（或拖进终端回车）：

1. 脚本自动检测本地改动并提交；
2. 屏幕提示 `请输入 GitHub Token` 时，**粘贴** token 后回车（输入不显示是正常的，别慌）；
3. 脚本会**自动识别这个 Token 属于哪个账号**，并核对仓库是否在该账号下——不用自己猜账号名；
4. 看到 `✅ 推送成功` 即完成。

Token **不回显、不存文件、不写进 git 配置**，只用于这一次推送。

> **关于账号**：推送脚本以「Token 实际所属账号」为准，不是写死的 SFYanming。
> 所以不管你用 `SFYanming` 还是 `qrq3838` 的 Token，只要仓库建在那个账号下就能推成功。
> 如果报「找不到仓库」，脚本会直接告诉你是哪个账号、仓库该建在哪，照提示做即可。

---

## 四、日常更新源码

把改好的源码同步进 `github_repo/` 对应目录，再跑一键推送脚本即可。
注意：
- `static/t.html` 不要手改，改 `static/index.html` 后跑 `python3 build_pages.py` 重新生成。
- 学员数据 `watchlist.json`、Token、Key 不要放进仓库（`.gitignore` 已排除）。
- 改 `engine/signal_engine.py` 前先记哈希，改后比对。

---

## 五、常见问题

- **`Repository not found`**：先确认仓库已在网页建好、账号是 `SFYanming`、Token 勾了 `repo`。
- **`_INVALID username or token`**：Token 复制不全或选成了细粒度 token；用 classic（ghp_ 开头）。
- **推送后检查干净度**（在仓库目录执行）：
  ```bash
  grep -c 'ghp_' .git/config   # 应为 0
  git config branch.main.remote # 应为 origin
  ```
- **Token 泄露**：去 https://github.com/settings/tokens 点 Revoke，已推代码不受影响。
