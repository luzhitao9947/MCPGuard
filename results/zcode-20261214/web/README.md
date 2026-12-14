# 实时调用页构建与单测

WSL Ubuntu 24.04 的仓库根目录，Node 22.21.1、npm 10.9.4，沿用现有锁文件与已安装的依赖。没有更换依赖。以下检查覆盖浏览器逻辑的纯函数及资源生成，不能作为 ZCode 模型调用的证据。

- [首次构建](first/build.log)运行 `npm --prefix web-admin test` 和 `npm --prefix web-admin run build`，25 项通过，Vite 构建退出 0。
- [最终复核](final/build.log)在补充 request_id 的类型标识和可选 decision_tool 类型后，再次执行 25 项单测。另建临时目录编译，逐个 cmp 确认与在用的 HTML、JS、CSS 文件字节相同。[最终源码和资产摘要](final/inputs.sha256)。
- [六项新增测试](../../../web-admin/liveData.test.mjs)使用构造的记录页检查分批装载、旧游标、保留容量、丢弃与截断、跨代际和延迟响应、业务失败与目录过滤、指纹对照。另沿用控制回执、课程页面、Trace 及实验图表的原有测试。
- Vite 提示单一 JS 包超过 500 kB。为保持 C 管理端的三个固定静态路径，继续输出单 JS 和单 CSS。最终 JS 约 703 kB，CSS 约 17 kB。

~~~sh
set -e
export PATH="$HOME/node22/bin:$PATH"
npm --prefix web-admin test
tmp=$(mktemp -d)
npm --prefix web-admin run build -- --outDir "$tmp"
for name in index.html assets/main.js assets/main.css; do
  cmp "$tmp/$name" "web-admin/dist/$name"
done
~~~
