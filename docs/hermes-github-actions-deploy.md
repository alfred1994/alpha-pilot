# 自动部署到服务器

推送 `main` → CI（`ci.yml`）通过 → `deploy-hermes.yml` 通过 SSH 执行 `scripts/deploy_hermes.sh`。
CI 没过时会有一个显式失败的 `Report blocked deploy`，生产保持原版本。fork 不会触发部署。

**合并到 `main` 会重启 AI 交易员，请在收盘后或周末进行。**

## 配置

Repository secrets：

| 名称 | 用途 |
| --- | --- |
| `HERMES_HOST`、`HERMES_USER` | 服务器地址与登录用户 |
| `HERMES_SSH_PRIVATE_KEY` | SSH 私钥（推荐）；没有时用 `HERMES_PASSWORD` |
| `HERMES_REPO_TOKEN` | 可选，仓库私有时用于拉代码 |

Repository variables（都有默认值）：

| 名称 | 默认值 |
| --- | --- |
| `HERMES_SSH_PORT` | `22` |
| `HERMES_PROJECT_DIR` | `/home/ubuntu/projects/alpha-pilot` |
| `HERMES_PYTHON_CMD` | `python3` |
| `HERMES_WEB_HOST` / `HERMES_WEB_PORT` | `127.0.0.1` / `8000` |
| `HERMES_PUBLIC_ORIGIN` | `https://alphapilot.pp.ua` |
| `HERMES_HEALTH_URL` | `https://alphapilot.pp.ua/api/status` |

服务器需要：能拉取仓库、Python 3.12、`loginctl enable-linger`，以及 `~/.hermes/.env`（内容参考 `env.example`，权限 600）。

## 部署脚本做什么

1. 检出指定提交，安装依赖，编译检查。
2. 停用并删除已退役的旧单元（旧规则交易、研究、Laya 等）。
3. 安装 `deploy/systemd/` 里的单元，启用全部定时器。
4. 重启 `agent`、`web`、`workspace-runner`、`workspace-observer`。
5. 等看板可以访问，再打印一次健康检查。

运行数据都在 `data/` 下且不入库，部署不会改动它们。

## 部署后验证

```bash
cd ~/projects/alpha-pilot
git log --oneline -n 1
systemctl --user list-units 'alpha-pilot-*' --all
systemctl --user list-timers 'alpha-pilot-*'
bash deploy/run.sh main.py --health
curl -fsS https://alphapilot.pp.ua/api/status
```

## 回滚

- **普通回滚**：在 `main` 上 `git revert` 有问题的提交并推送，走同一条流水线。
- **应急**：在服务器上 `git checkout --detach <提交>`，再 `systemctl --user restart alpha-pilot-agent alpha-pilot-web`。下次推送 `main` 会覆盖它。
- **回到 2026-12-25 重构之前**：代码在标签 `legacy-final-20261225`；旧单元文件和旧账本在服务器 `~/alpha-pilot-archive/20261225/`。
  先停掉 `alpha-pilot-agent`，检出标签并重装依赖，把归档的账本放回 `data/`、单元放回 `~/.config/systemd/user/`，再 `daemon-reload` 并启动。新旧版本不能同时运行。

## 常见失败

- `HERMES_HOST is required`：没有配置 secret。
- `Permission denied (publickey)`：服务器 `authorized_keys` 没有对应的公钥。
- `web dashboard did not become ready`：看 `journalctl --user -u alpha-pilot-web -n 50`。
- 单元起不来：看 `systemctl --user status <单元>`，多半是 `~/.hermes/.env` 缺变量或 `.venv` 损坏。
