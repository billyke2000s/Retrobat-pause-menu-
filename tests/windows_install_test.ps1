# Installs the real .exe into a pretend RetroBat (awkward folder name on purpose) and opens the menu over a pretend game.
$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot
$env:PAUSEMENU_NOPAUSE = '1'
$rb = Join-Path $env:RUNNER_TEMP 'My Games & Stuff (USA) [250 GB]\RetroBat'
$pm = Join-Path $rb 'Retrobat-pause-menu--main'
$es = Join-Path $rb 'emulationstation\.emulationstation'
$shots = Join-Path $repo 'shots'; New-Item -ItemType Directory -Force $shots | Out-Null
function Check($ok, $what) { if ($ok) { "PASS  $what" } else { "FAIL  $what"; Get-Content -LiteralPath "$pm\RetroPauseMenu.log" -EA SilentlyContinue; throw $what } }
function WaitFor($what, $secs, [scriptblock]$test) { $t = Get-Date; while (((Get-Date) - $t).TotalSeconds -lt $secs) { if (& $test) { "PASS  $what ({0:n1}s)" -f ((Get-Date) - $t).TotalSeconds; return }; Start-Sleep -Milliseconds 250 }; Check $false $what }
function Menu { @(Get-Process RetroPauseMenu -EA SilentlyContinue | Where-Object { $_.Path -eq "$pm\RetroPauseMenu.exe" }) }
function Log { (Get-Content -LiteralPath "$pm\RetroPauseMenu.log" -Raw -EA SilentlyContinue) + '' }
function Bat($path) { $p = Start-Process -FilePath $env:ComSpec -ArgumentList "/d /s /c `"`"$path`"`"" -PassThru -WindowStyle Hidden; $null = $p.Handle; if (-not $p.WaitForExit(60000)) { throw "timeout: $path" }; $p.ExitCode }

# --- wrong place: must refuse and write nothing
$bad = Join-Path $env:RUNNER_TEMP 'not retrobat\PauseMenu'; New-Item -ItemType Directory -Force $bad | Out-Null
Copy-Item "$repo\install.bat", "$repo\RetroPauseMenu.exe" -Destination $bad
Check ((Bat "$bad\install.bat") -eq 1) 'install.bat refuses outside RetroBat'

# --- pretend RetroBat
[IO.Directory]::CreateDirectory($pm) | Out-Null; [IO.Directory]::CreateDirectory($es) | Out-Null
foreach ($f in 'install.bat', 'uninstall.bat', 'config.json', 'RetroPauseMenu.exe') { [IO.File]::Copy("$repo\$f", "$pm\$f", $true) }
$csc = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$fake = Join-Path $env:RUNNER_TEMP 'emulatorLauncher.exe'
& $csc /nologo /target:winexe /r:System.Windows.Forms.dll /r:System.Drawing.dll "/out:$fake" "$repo\tests\FakeGame.cs"
[IO.File]::Copy($fake, "$rb\emulationstation\emulatorLauncher.exe", $true)
[IO.File]::WriteAllText("$es\es_settings.cfg", "<?xml version=`"1.0`"?>`r`n<config>`r`n`t<string name=`"LastSystem`" value=`"snes`" />`r`n</config>`r`n")
Set-Content -LiteralPath "$pm\RetroPauseMenu.exe" -Stream Zone.Identifier -Value "[ZoneTransfer]`r`nZoneId=3"

# --- install
Check ((Bat "$pm\install.bat") -eq 0) 'install.bat succeeds'
Check (-not (Get-Item -LiteralPath "$pm\RetroPauseMenu.exe" -Stream Zone.Identifier -EA SilentlyContinue)) 'download mark cleared'
WaitFor 'menu starts after install' 60 { (Log) -match 'Started\. Open with' }
WaitFor 'RetroArch remote control setting written' 20 { (Get-Content -LiteralPath "$es\es_settings.cfg" -Raw) -match 'global\.retroarch\.network_cmd_enable" value="true"' }

# --- "RetroBat opens": only the start script runs it
Menu | Stop-Process -Force; WaitFor 'menu stopped' 10 { (Menu).Count -eq 0 }
Remove-Item -LiteralPath "$pm\RetroPauseMenu.log"
Check ((Bat "$es\scripts\start\pausemenu.bat") -eq 0) 'RetroBat start script runs'
WaitFor 'menu starts with RetroBat' 60 { (Log) -match 'Started\. Open with' }

# --- "a game starts" while the menu is not running: hook restores settings and brings the menu back
Menu | Stop-Process -Force; WaitFor 'menu stopped' 10 { (Menu).Count -eq 0 }
Remove-Item -LiteralPath "$pm\RetroPauseMenu.log"
[IO.File]::WriteAllText("$es\es_settings.cfg", "<?xml version=`"1.0`"?>`r`n<config>`r`n</config>`r`n")
$t = Get-Date
Check ((Bat "$es\scripts\game-start\pausemenu-settings-wait.bat") -eq 0) ('game-start script runs')
'INFO  game-start script took {0:n1}s' -f ((Get-Date) - $t).TotalSeconds
Check ((Get-Content -LiteralPath "$es\es_settings.cfg" -Raw) -match 'network_cmd_enable') 'settings put back before the game'
WaitFor 'menu recovered by game-start' 60 { (Log) -match 'Started\. Open with' }
Start-Sleep 5; Check ((Menu).Count -gt 0) 'recovered menu stays running'

# --- open the menu over a game with F10
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type 'using System;using System.Runtime.InteropServices;public class K{[DllImport("user32.dll")]public static extern void keybd_event(byte v,byte s,uint f,UIntPtr e);[DllImport("user32.dll")]public static extern bool SetProcessDPIAware();}'
[K]::SetProcessDPIAware() | Out-Null
function Key($vk) { [K]::keybd_event($vk, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 200; [K]::keybd_event($vk, 0, 2, [UIntPtr]::Zero); Start-Sleep -Milliseconds 400 }
function Shot($n) { $b = [Windows.Forms.Screen]::PrimaryScreen.Bounds; $i = New-Object Drawing.Bitmap $b.Width, $b.Height; $g = [Drawing.Graphics]::FromImage($i); $g.CopyFromScreen($b.Location, [Drawing.Point]::Empty, $b.Size); $i.Save("$shots\$n.png"); $g.Dispose(); $i.Dispose() }
try { Set-DisplayResolution -Width 1920 -Height 1080 -Force } catch { 'INFO  could not change resolution' }
$game = Start-Process -FilePath "$rb\emulationstation\emulatorLauncher.exe" -ArgumentList '-system snes -emulator libretro -core snes9x -rom "C:\roms\snes\My Test Game (USA).sfc"' -PassThru
Start-Sleep 5
Key 0x79
WaitFor 'F10 opens the menu' 10 { (Log) -match 'Menu opened: My Test Game' }
WaitFor 'game is frozen' 10 { (Log) -match 'Game frozen' }
Start-Sleep 2; Shot 'menu'
Key 0x1B
WaitFor 'Esc resumes the game' 10 { (Log) -match 'Menu closed' }
Check (-not $game.HasExited) 'game still running'
$game.Kill(); Get-Process emulatorLauncher -EA SilentlyContinue | Stop-Process -Force
Check ((Log) -notmatch 'tick failed|Unhandled|CRITICAL') 'no errors in log'
Log

# --- uninstall
Check ((Bat "$pm\uninstall.bat") -eq 0) 'uninstall.bat succeeds'
Check (-not (Test-Path -LiteralPath "$es\scripts\start\pausemenu.bat") -and -not (Test-Path -LiteralPath "$es\scripts\game-start\pausemenu-settings-wait.bat")) 'start-up scripts removed'
WaitFor 'menu stopped by uninstall' 10 { (Menu).Count -eq 0 }
'ALL PASSED'
