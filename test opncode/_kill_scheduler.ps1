$procs = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*transfer_ownership.py*' -and $_.CommandLine -like '*--wait*' }
foreach ($p in $procs) {
  Write-Output "Stopping PID $($p.ProcessId): $($p.CommandLine)"
  Stop-Process -Id $p.ProcessId -Force
}
