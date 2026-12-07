# 试跑用例

按用户选定的角色构造 2 至 4 个真实请求。至少包含一个应选用 Skill 的任务及一个用词相似、目标不同的任务。用例输入只包含该角色在实际执行时能得到的信息。

- `prompt` 是完整的用户请求和必需材料。
- `should_trigger` 标记是否应选用 Skill。
- `expected` 写明可观察的行为和产出标准。
- `scripts` 填写用例必须实际执行的包内脚本相对路径。涉及产物时，在预期里写清应验证的文件内容。

试跑失败时分别检查选用结果、产出质量和运行环境。根据证据修订草稿或纠正用例，保留用户需求对应的验收标准。

参考 https://github.com/anthropics/skills/tree/main/skills/skill-creator
