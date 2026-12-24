# 任务沙箱镜像：快沙箱镜像加 git、node 和国内镜像配置。apt 包由 apt 自己校验签名。
ARG BASE
FROM ${BASE}
USER 0:0
COPY sources.list /etc/apt/sources.list
COPY 99ling /etc/apt/apt.conf.d/99ling
RUN rm -f /etc/apt/sources.list.d/* && apt-get update && apt-get install -y --no-install-recommends git nodejs npm curl && apt-get clean && rm -rf /var/lib/apt/lists/*
COPY pip.conf /etc/pip.conf
COPY npmrc /etc/npmrc
# Debian 带的 npm 9.2 走代理时不发用户名和密码，11-08 实测全是 407。新版装到 /usr/local，要告诉它配置和全局目录还在老地方
ENV NPM_CONFIG_GLOBALCONFIG=/etc/npmrc NPM_CONFIG_PREFIX=/usr/local
RUN npm install -g npm@10.9.2 && npm cache clean --force
COPY gitconfig /etc/gitconfig
COPY job_supervisor.py job_collect.py /opt/
RUN chmod 0555 /opt/job_supervisor.py /opt/job_collect.py
WORKDIR /work
CMD ["/usr/local/bin/python", "-I", "/opt/job_supervisor.py"]
