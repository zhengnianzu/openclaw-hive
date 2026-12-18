# OpenClaw 26.10.6-fix1 派生镜像

`Dockerfile.openclaw-26.10.6-fix1` 保留基础镜像中的 OpenClaw harness，并添加：

- `/home/ma-user/obsutil/obsutil` 与 `/usr/local/bin/obsutil`；
- `/home/ma-user/.openclaw/skills/{serper,image-search}`；
- `/home/ma-user/xiaoyi-device-env`；
- `/home/ma-user/skills_library/<skill>/`；
- 清华 PyPI 源安装的 7 个指定 Python 包。

## 准备构建材料

在本目录执行（obsutil 使用本机已有配置）：

```bash
obsutil cp \
  obs://s3-asset-b-hd-cce-aifm-nlp-exp/zengxiang/images-make/default_skills/ \
  ./default_skills -r -f
obsutil cp \
  obs://s3-asset-b-hd-cce-aifm-nlp-exp/zengxiang/images-make/xiaoyi-device-env/ \
  ./xiaoyi-device-env -r -f
```

Dockerfile 也会从 OBS 下载这三套材料；上述本地副本用于 `COPY` 到指定运行目录。

## 构建

不要在命令历史中直接使用真实密钥；通过受控的 CI 变量或权限受限的环境文件传入：

```bash
export OBS_AK='<你的 OBS Access Key>'
export OBS_SK='<你的 OBS Secret Key>'
docker build \
  --build-arg OBS_AK="$OBS_AK" \
  --build-arg OBS_SK="$OBS_SK" \
  -f Dockerfile.openclaw-26.10.6-fix1 \
  -t swr.cn-east-4.myhuaweicloud.com/rl_team/openclaw:<new-tag> .
```

**本需求要求将 OBS 凭证固化到镜像，因此凭证会进入镜像内容。仅限受控仓库分发。**
新镜像使用新 tag，不覆盖已有 `openclaw:26.10.6-fix1`。

本文件仅完成静态编写；尚未下载构建上下文、构建镜像或进行实际验收。
