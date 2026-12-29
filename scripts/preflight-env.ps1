#Requires -Version 7.0
<#
.SYNOPSIS
    Windows 开工前只读体检。返回 PASS (0)、NEEDS_OWNER_CLEANUP (1) 或 BLOCKED (2)。
.EXAMPLE
    pwsh -NoProfile -File scripts/preflight-env.ps1 -Json
#>
[CmdletBinding()]
param([switch]$Json)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repoRoot = Split-Path -Parent $PSScriptRoot
$project = 'Manufacturing-AI-Knowledge-Base'
$tempRoot = 'E:\Temp\ai-coding'
$findings = [System.Collections.Generic.List[object]]::new()
$dockerAction = '请老板按项目归属核对并定向清理已结束任务的 Docker 资源。白名单保护 n8n、dify 等非本项目常驻容器、关联网络和卷及通用基础镜像。禁止全局 prune。'

function Add-Finding($area, $level, $summary, $action = '') {
    $findings.Add([pscustomobject]@{ area = $area; level = $level; summary = $summary; action = $action })
}

function Read-Command($command, [string[]]$arguments) {
    $null = Get-Command $command -CommandType Application
    # 原始诊断可能含账号、内网地址或凭据，报告只保留命令类别与退出码。
    $lines = & $command @arguments 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "$command $($arguments[0]) 退出码 $LASTEXITCODE"
    }
    $lines
}

if (-not $IsWindows) {
    Add-Finding 'Host' 'BLOCK' '此门禁需要 Windows 宿主环境。' '请从项目的 Windows 工作树运行 PowerShell 7。'
} else {
    try {
        $os = Get-CimInstance Win32_OperatingSystem
        $freeGiB = $os.FreePhysicalMemory / 1MB  # CIM 单位为 KiB。
        $level = if ($freeGiB -lt 2) { 'BLOCK' } elseif ($freeGiB -lt 4) { 'WARN' } else { 'OK' }
        $action = if ($level -ne 'OK') { '请老板关闭已确认的高耗内存任务或等待其完成，释放至至少 4 GiB 后复检。' }
        Add-Finding 'HostRAM' $level ('可用物理内存 {0:N2} / {1:N2} GiB（低于 4 预警，低于 2 阻断）' -f $freeGiB, ($os.TotalVisibleMemorySize / 1MB)) $action
    } catch {
        Add-Finding 'HostRAM' 'BLOCK' '无法读取宿主物理内存。' '请老板检查 Windows CIM 服务及访问权限后复检。'
    }

    try {
        $heavy = @(Get-CimInstance Win32_Process | Where-Object {
            $_.Name -match '^(ffmpeg|HandBrakeCLI|blender|obs64|postgres)\.exe$' -or
            ($_.Name -match '^(node|chrome|msedge|docker|docker-compose)\.exe$' -and
                $_.CommandLine -match '(?i)vitest|playwright|headless|\bpnpm\b.*\bbuild\b|docker-compose.*\b(up|build)\b|\bcompose\s+(up|build)\b')
        })
        $counts = ($heavy | Group-Object Name | ForEach-Object { "$($_.Name) × $($_.Count)" }) -join '、'
        if ($heavy.Count) {
            Add-Finding 'HeavyProcesses' 'WARN' "检出重负载候选进程 $($heavy.Count) 个（$counts）。" '请老板确认归属并错峰，等待占用本机验证通道的任务退出后复检。'
        } else {
            Add-Finding 'HeavyProcesses' 'OK' '未检出已知重负载候选进程。'
        }
    } catch {
        Add-Finding 'HeavyProcesses' 'WARN' '无法读取重负载进程清单。' '请老板核对本机重型任务及验证通道。'
    }

    foreach ($drive in 'C', 'E') {
        try {
            $freeGiB = (Get-PSDrive -Name $drive -PSProvider FileSystem).Free / 1GB
            $level = if ($freeGiB -lt 20) { 'BLOCK' } else { 'OK' }
            $action = if ($level -ne 'OK') { "请老板检查 ${drive}: 占用并定向释放空间至至少 20 GiB。" }
            Add-Finding "Disk_$drive" $level ('{0}: 剩余 {1:N2} GiB（最低 20 GiB）' -f $drive, $freeGiB) $action
        } catch {
            Add-Finding "Disk_$drive" 'BLOCK' "无法读取 ${drive}: 可用空间。" '请老板检查磁盘是否挂载及访问权限。'
        }
    }

    try {
        $dirs = @()
        if (Test-Path -LiteralPath $tempRoot -PathType Container) {
            $dirs = @(Get-ChildItem -LiteralPath $tempRoot -Directory -Force -Filter "$project-*")
        }
        # 枚举文件大小时跳过重解析点，避免把外部目录计作本项目缓存。
        $options = [IO.EnumerationOptions]::new()
        $options.AttributesToSkip = [IO.FileAttributes]::ReparsePoint
        $options.IgnoreInaccessible = $false
        $cache = @(foreach ($dir in $dirs | Where-Object { -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) }) {
            $bytes = 0L
            $pending = [System.Collections.Generic.Stack[IO.DirectoryInfo]]::new()
            $pending.Push($dir)
            while ($pending.Count) {
                # 逐目录关闭枚举句柄，避免递归预开大量目录。
                foreach ($entry in $pending.Pop().EnumerateFileSystemInfos('*', $options)) {
                    if ($entry -is [IO.DirectoryInfo]) {
                        $pending.Push($entry)
                    } else {
                        $bytes += $entry.Length
                    }
                }
            }
            [pscustomobject]@{ Name = $dir.Name; Bytes = $bytes }
        })
        $totalGiB = ($cache | Measure-Object Bytes -Sum).Sum / 1GB
        $summary = '{0}\{1}-* 共 {2} 个实目录，合计 {3:N2} GiB，跳过 {4} 个目录链接。' -f `
            $tempRoot, $project, $cache.Count, $totalGiB, ($dirs.Count - $cache.Count)
        if ($totalGiB -gt 5) {
            $largest = ($cache | Sort-Object Bytes -Descending | Select-Object -First 3 | ForEach-Object {
                '{0} ({1:N2} GiB)' -f $_.Name, ($_.Bytes / 1GB)
            }) -join '、'
            Add-Finding 'TempArtifacts' 'WARN' "$summary 超过 5 GiB。占用较大的目录：$largest。" '请老板核对目录对应版本和任务状态，仅清理已收尾的过程产物并保留必要验收归档。'
        } else {
            Add-Finding 'TempArtifacts' 'OK' $summary
        }
    } catch {
        Add-Finding 'TempArtifacts' 'WARN' '无法完整统计本项目缓存。' "请老板检查 $tempRoot 的访问权限或占用后复检。"
    }

    try {
        $version = Read-Command docker @('info', '--format', '{{.ServerVersion}}')
        if (-not $version) { throw 'Docker 未返回服务端版本' }
        Add-Finding 'DockerEngine' 'OK' "Docker 引擎可达（$version）。"
    } catch {
        Add-Finding 'DockerEngine' 'BLOCK' 'Docker CLI 缺失、引擎不可达或未返回服务端版本。' '请老板核对 Docker Desktop、引擎和当前 Docker context，必要时手动启动，确认就绪后复检。'
    }

    if ($version) {
        try {
            $containers = @(Read-Command docker @('ps', '-a', '--format', '{{.State}}'))
            $stopped = @($containers -match '^(exited|created|dead)$').Count
            $running = @($containers -eq 'running').Count
            $networks = @(Read-Command docker @('network', 'ls', '-q')).Count
            $volumes = @(Read-Command docker @('volume', 'ls', '-q')).Count
            $usage = Read-Command docker @('system', 'df', '--format', '{{json .}}') | ForEach-Object { ConvertFrom-Json -InputObject $_ }
            $buildCache = $usage | Where-Object Type -eq 'Build Cache' | Select-Object -First 1
            if ($buildCache.Size -notmatch '^(?<size>\d+(?:\.\d+)?)\s*(?<unit>B|kB|MB|GB|TB|PB)$') {
                throw 'Docker 未返回可识别的构建缓存占用'
            }
            $units = @{ B = 1e-9; kB = 1e-6; MB = 1e-3; GB = 1; TB = 1e3; PB = 1e6 }
            $cacheGB = [double]::Parse($Matches.size, [cultureinfo]::InvariantCulture) * $units[$Matches.unit]
            $summary = "容器 $($containers.Count) 个（运行 $running、已停或未启动 $stopped），网络 $networks 个，卷 $volumes 个，构建缓存 $($buildCache.TotalCount) 项 / $($buildCache.Size)（可回收 $($buildCache.Reclaimable)）。"
            if ($stopped -gt 20 -or $networks -gt 15 -or $volumes -gt 25 -or $cacheGB -ge 15) {
                Add-Finding 'DockerUsage' 'WARN' "$summary 达到堆积线（已停 >20、网络 >15、卷 >25 或构建缓存 ≥15 GB）。" $dockerAction
            } else {
                Add-Finding 'DockerUsage' 'OK' $summary
            }
        } catch {
            Add-Finding 'DockerUsage' 'BLOCK' "无法完整读取 Docker 资源规模（$($_.Exception.Message)）。" "请老板先核对 Docker 引擎和 CLI 后复检。$dockerAction"
        }
    }

    try {
        $worktrees = @(Read-Command git @('-C', $repoRoot, 'worktree', 'list', '--porcelain'))
        # Git 把主工作树列在第一项。即使从 Orca 子工作树运行，也检查主工作树。
        $mainPath = ($worktrees | Where-Object { $_.StartsWith('worktree ') } | Select-Object -First 1) -replace '^worktree ', ''
        $extra = @($worktrees -like 'worktree *').Count - 1
        $prunable = @($worktrees -match '^prunable(?: |$)').Count
        if ($extra -gt 3 -or $prunable) {
            Add-Finding 'Worktrees' 'WARN' "额外 worktree $extra 个，其中 Git 标记 prunable $prunable 个。" '请老板核对活动会话及未合入分支，仅清理明确已收尾的旧工作树。'
        } else {
            Add-Finding 'Worktrees' 'OK' "额外 worktree $extra 个，Git 标记 prunable $prunable 个。"
        }
        $branch = Read-Command git @('-C', $mainPath, 'rev-parse', '--abbrev-ref', 'HEAD')
        # 禁止 status 为刷新缓存写入索引，同时禁用仓库自定义的文件监控。
        $dirty = @(Read-Command git @('--no-optional-locks', '-C', $mainPath, '-c', 'core.fsmonitor=false',
            'status', '--porcelain', '--untracked-files=normal', '--ignore-submodules=none'))
        $local = Read-Command git @('-C', $mainPath, 'rev-parse', 'HEAD')
        if ($branch -ne 'main' -or $dirty.Count) {
            Add-Finding 'GitMain' 'WARN' "主工作树分支 $branch，未提交项 $($dirty.Count) 个。" '请老板确认并处理改动，保持主工作树干净并回到 main。'
        } else {
            Add-Finding 'GitMain' 'OK' '主工作树处于 main，且状态干净。'
        }
        # ls-remote 只查远端实际分支头，不 fetch，也不调用凭据助手。
        $env:GIT_TERMINAL_PROMPT = '0'
        $remote = Read-Command git @('-C', $mainPath, '-c', 'credential.helper=', '-c', 'http.lowSpeedLimit=1',
            '-c', 'http.lowSpeedTime=15', 'ls-remote', '--exit-code', 'origin', 'refs/heads/main')
        $remoteSha = ($remote -split '\s+')[0]
        if ($branch -eq 'main' -and $local -eq $remoteSha) {
            Add-Finding 'GitSync' 'OK' "主工作树 main 与远端 origin/main 同步（$($local.Substring(0, 8))）。"
        } else {
            Add-Finding 'GitSync' 'WARN' "主工作树 HEAD $local（$branch），远端 origin/main $remoteSha。" '请老板核对主工作树分支与提交差异，按授权同步 main 后复检。'
        }
    } catch {
        Add-Finding 'Git' 'BLOCK' '无法完整确认主工作树或远端 main 状态。' '请老板检查工作树、Git CLI 和 origin 网络访问后复检。'
    }

    try {
        $null = Read-Command gh @('auth', 'status', '--hostname', 'github.com')
        Add-Finding 'GitHubAuth' 'OK' 'gh auth status 验证通过。'
    } catch {
        Add-Finding 'GitHubAuth' 'BLOCK' 'gh 未安装或认证检查失败。' '请老板核对 gh CLI、网络和登录状态，必要时手动执行 gh auth login，再复检。'
    }
}

$exitCode = if ($findings.level -contains 'BLOCK') { 2 } elseif ($findings.level -contains 'WARN') { 1 } else { 0 }
$status = @('PASS', 'NEEDS_OWNER_CLEANUP', 'BLOCKED')[$exitCode]
if ($Json) {
    [pscustomobject]@{ project = $project; status = $status; exitCode = $exitCode; findings = $findings } | ConvertTo-Json -Depth 4
} else {
    Write-Output "=== $project 开工前体检 | $status（退出码 $exitCode） ==="
    foreach ($finding in $findings) {
        Write-Output ("[{0}] {1} | {2}" -f $finding.level, $finding.area, $finding.summary)
        if ($finding.action) { Write-Output "      $($finding.action)" }
    }
    if ($exitCode) {
        Write-Output '暂停编码派发。汇报实测指标与选项，由老板处理或批准清理，复检 PASS 后开工。'
    }
}
exit $exitCode
