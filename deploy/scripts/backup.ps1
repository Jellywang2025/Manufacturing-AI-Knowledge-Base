param([string]$Archive)

$ErrorActionPreference = 'Stop'
$python = $env:BACKUP_PYTHON
if (-not $python) { $python = (Get-Command python -ErrorAction Stop).Source }
& $python -c 'import sys; sys.exit(sys.version_info < (3, 12))'
if ($LASTEXITCODE -ne 0) { throw '需要 Python 3.12+，可通过 BACKUP_PYTHON 指定。' }
$arguments = @('backup', (Split-Path -Parent $PSScriptRoot))
if ($Archive) { $arguments += $Archive }
& $python -X utf8 (Join-Path $PSScriptRoot 'backup_restore.py') @arguments
exit $LASTEXITCODE
