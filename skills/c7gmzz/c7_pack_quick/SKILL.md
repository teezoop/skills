---
name: c7_pack_quick
description: 在 C7 引擎根目录调用项目自带的 c7fastbuild.py 执行快速打包。用户明确要求 C7 快速打包、打快速包或运行 C7 Fast Build 时可自动触发。仅提到普通打包、询问用法、生成命令、分析日志或修改打包脚本时不触发。
---

# C7 快速打包

## 调用

`/c7_pack_quick <RemotePakVersion> <DisperseChannel> <打包平台>`

也接受明确的自然语言请求，例如“帮我给 C7 快速打一个 Android 包，RemotePakVersion 为 1501109，DisperseChannel 为 MainlineHZStable”。示例中的值不作为默认值。

## 执行前检查

1. 仅使用用户为本次打包明确提供的三个参数。主动调用和自然语言触发都要检查。缺失、空白、未替换的占位符或含义不明均视为未指定。一次列出所有缺失项，提示上述调用格式并立即终止。不得从历史打包记录、环境变量、当前分支或最新 CL 补值。
2. 打包平台仅支持 `IOS`、`Android`、`Win64`、`OpenHarmony`，可忽略大小写匹配。不支持的平台需列出可选值并终止。版本号和渠道保持原文，各作为一个独立参数传入，不接受附加命令行选项。
3. 优先使用用户明确指定的 C7 引擎根目录。未指定时，从当前项目工作目录逐级向上查找同时包含 `Engine/Build/BatchFiles/RunUAT.bat` 和 `Client/C7.uproject` 的目录。保留经过目录联接的项目路径，不能按脚本的物理路径反推引擎根目录。无法确定根目录时终止并提示用户提供路径。

## 执行

把命令工作目录设为已确定的引擎根目录。用本次请求中的实际值显式设置三个 PowerShell 字符串变量 `$RemotePakVersion`、`$DisperseChannel`、`$Platform`。安全引用各值，不把用户输入拼接为可执行代码。每次只执行用户指定平台对应的命令，不追加其他参数。脚本缺失时展示检查过的绝对路径，不创建、下载或改用其他脚本。

使用能持续读取输出和查询退出状态的命令会话。首次等待约 10 秒，仍在运行时保留会话标识并按下文跟踪进度，不能一直阻塞到命令结束才向用户汇报。

```powershell
$missing = @(
    if ([string]::IsNullOrWhiteSpace($RemotePakVersion)) { 'RemotePakVersion' }
    if ([string]::IsNullOrWhiteSpace($DisperseChannel)) { 'DisperseChannel' }
    if ([string]::IsNullOrWhiteSpace($Platform)) { '打包平台' }
)
if ($missing.Count) {
    throw "未启动 C7 快速打包，请明确指定 $($missing -join '、')。用法 /c7_pack_quick <RemotePakVersion> <DisperseChannel> <打包平台>"
}
if ($Platform -notin 'IOS', 'Android', 'Win64', 'OpenHarmony') {
    throw '打包平台仅支持 IOS、Android、Win64、OpenHarmony。'
}
if ($RemotePakVersion -like '-*' -or $DisperseChannel -like '-*') {
    throw '请提供实际的 RemotePakVersion 和 DisperseChannel，不能传入命令行选项。'
}
$scriptPath = Join-Path (Get-Location).Path 'Client/Build/C7.Automation/c7fastbuild.py'
if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) {
    throw "未启动 C7 快速打包，找不到项目脚本 $scriptPath。请检查引擎根目录和项目文件。"
}
if (-not (Test-Path -LiteralPath 'Engine/Build/BatchFiles/RunUAT.bat' -PathType Leaf) -or
    -not (Test-Path -LiteralPath 'Client/C7.uproject' -PathType Leaf)) {
    throw "当前目录 $((Get-Location).Path) 不是完整的 C7 引擎根目录，请指定正确的引擎根目录。"
}
$startTime = Get-Date
$logPath = Join-Path ([IO.Path]::GetTempPath()) "c7_pack_quick-$Platform-$([guid]::NewGuid().ToString('N')).log"
Write-Output "C7 快速打包  RemotePakVersion=$RemotePakVersion  DisperseChannel=$DisperseChannel  平台=$Platform"
Write-Output "开始时间 $($startTime.ToString('s'))  本次日志 $logPath"
$previousUnbuffered = $env:PYTHONUNBUFFERED
try {
    $env:PYTHONUNBUFFERED = '1'
    & {
        switch ($Platform) {
            'IOS'         { python Client/Build/C7.Automation/c7fastbuild.py $RemotePakVersion $DisperseChannel IOS }
            'Android'     { python Client/Build/C7.Automation/c7fastbuild.py $RemotePakVersion $DisperseChannel Android }
            'Win64'       { python Client/Build/C7.Automation/c7fastbuild.py $RemotePakVersion $DisperseChannel Win64 }
            'OpenHarmony' { python Client/Build/C7.Automation/c7fastbuild.py $RemotePakVersion $DisperseChannel OpenHarmony }
        }
    } 2>&1 | Tee-Object -LiteralPath $logPath
    $buildExitCode = $LASTEXITCODE
} finally {
    $env:PYTHONUNBUFFERED = $previousUnbuffered
}
Write-Output "耗时 $((Get-Date) - $startTime)  退出码 $buildExitCode  本次日志 $logPath"
if ($buildExitCode -ne 0) { throw "C7 快速打包失败，退出码 $buildExitCode。" }

# 只在 iOS 打包成功后，为 Payload 中的应用关联调试符号。
if ($Platform -eq 'IOS') {
    try {
        $gitRoot = git rev-parse --show-toplevel
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($gitRoot)) {
            throw '无法从本次打包的引擎根目录确定 Git 根目录。'
        }
        $source = Join-Path $gitRoot 'Client/Binaries/IOS/C7.dSYM'
        $link = Join-Path $gitRoot 'Client/Binaries/IOS/Payload/C7.app.dSYM'
        $payload = Split-Path -Parent $link
        if (-not (Test-Path -LiteralPath $source)) { throw "找不到符号文件 $source" }
        if (-not (Test-Path -LiteralPath $payload -PathType Container)) { throw "找不到目录 $payload" }

        $entry = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
        $alreadyLinked = $null -ne $entry
        if (-not $alreadyLinked) {
            if ($IsWindows) {
                $null = New-Item -ItemType SymbolicLink -Path $link -Target $source -ErrorAction Stop
            } else {
                ln -s "$source" "$link"
                if ($LASTEXITCODE -ne 0) { throw "ln -s 失败，退出码 $LASTEXITCODE" }
            }
            $entry = Get-Item -LiteralPath $link -Force -ErrorAction Stop
        }
        if ($entry.LinkType -ne 'SymbolicLink') { throw "$link 已被普通文件或目录占用，已保留原内容。" }
        $target = [IO.Path]::GetFullPath($entry.LinkTarget, $payload)
        if ($target -ne [IO.Path]::GetFullPath($source)) {
            throw "$link 指向 $target，预期为 $source，未覆盖现有链接。"
        }
        $status = if ($alreadyLinked) { '已存在，跳过创建' } else { '已创建' }
        $message = "iOS 符号链接$status  $link -> $source"
        Add-Content -LiteralPath $logPath -Value $message
        Write-Output $message
    } catch {
        $message = "iOS 打包成功，但符号链接步骤失败。$($_.Exception.Message)"
        Add-Content -LiteralPath $logPath -Value $message
        throw $message
    }
}
```

## iOS 符号链接

仅在 iOS 打包脚本退出码为 0 时执行上面的软链接步骤。使用本次打包所在 Git 仓库的根目录，保留 `Client` 的目录联接路径。已有正确软链接时跳过创建。若源文件缺失、目标冲突或创建失败，保留现状并报告原因，不删除、覆盖或重新打包。

## 跟踪进度

- **持续跟踪同一次打包。** 每隔约 20～30 秒检查原会话的运行状态并读取新增输出。使用 `exec_command` 时，后续用 `write_stdin` 传入原 `session_id` 和空字符串轮询。等待超时只表示本轮暂未结束，不要重复启动打包。
- **核对本次日志。** 记录启动时输出的日志绝对路径。终端输出被截断或长时间没有变化时，在另一条只读命令中用 `Get-Content -LiteralPath '<本次日志绝对路径>' -Tail 80` 查看最近记录。必要时跟踪本次 RunUAT 或 UBT 明确输出的日志路径。核对时间和任务信息，避免混入其他构建的日志。
- **主动向用户汇报。** 启动后简述平台、版本和渠道。主要阶段切换、出现阻塞或需要用户输入时及时更新。长阶段约每分钟用一两句话概括当前阶段、已用时间和最新进展。合并短时间内重复的输出，不逐行转发日志。
- **以实际输出为准。** 根据 `[c7fastbuild] download`、`progress`、`skip download`、`unzip`、`staged build ready` 和 `C7 BuildTask:… STARTED`、`C7 BuildTask::… COMPLETED` 识别进度。下载百分比只代表当前文件，编译计数只代表当前任务。不要推算整包百分比或剩余时间。
- **日志静默时**核对会话是否还在运行、日志大小和最后写入时间。向用户说明最后确认的阶段及静默时长，继续跟踪。不能仅凭日志静默判定卡死，也不要自行终止或重试。

## 结束汇报

等原打包脚本退出，核对 Python 退出码和最后的日志。单个任务完成不代表整包成功。汇报平台、版本、渠道、总耗时、结果和可点击的本次日志绝对路径。成功时列出日志中明确给出的产物路径。失败或中断时说明所在阶段、脚本退出码和首条关键错误。若结尾只有失败摘要，向前查找具体报错。不自动重试或切换平台。无法确认退出状态时明确说明结果未确认。

iOS 打包成功后，等符号链接步骤结束再汇报。单独列出软链接状态（已创建、已存在或失败），并给出链接路径及其指向的符号文件路径。软链接失败时明确说明打包本身已成功。
