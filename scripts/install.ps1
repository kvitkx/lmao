<#
.SYNOPSIS
Interactive installer for lmao on Windows (PowerShell 5.1+ and 7+).
Run without flags: irm <url>/scripts/install.ps1 | iex
Run with flags:    & ([scriptblock]::Create((irm <url>/scripts/install.ps1))) -Mode prebuilt -Yes
#>
# Run inside a scriptblock so `irm ... | iex` does not leak variables, ValidateSet, or preferences.
& {
    [CmdletBinding()]
    param(
        [ValidateSet("", "prebuilt", "compose", "local")]
        [string]$Mode = "",
        [ValidateSet("", "dockerhub", "ghcr")]
        [string]$Registry = "",
        [ValidateSet("", "web", "cli")]
        [string]$Surface = "",
        [ValidateSet("", "host", "ollama", "llamacpp", "none")]
        [string]$Runtime = "",
        [ValidateSet("", "0", "1")]
        [string]$Gpu = "",
        [string]$ModelsDir = "",
        [string]$Dir = (Join-Path ([Environment]::GetFolderPath("UserProfile")) ".lmao"),
        [string]$PullModel = "",
        [switch]$DryRun,
        [switch]$Yes
    )
    Set-StrictMode -Version Latest
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    $RepoUrl = "https://github.com/kvitkx/lmao.git"
    $RepoSlug = "kvitkx/lmao"
    $DockerHubImage = "docker.io/kvitkx/lmao:latest"
    $GhcrImage = "ghcr.io/kvitkx/lmao:latest"

    function Write-Step([string]$Message) { Write-Host "==> $Message" }
    function Has-Cmd([string]$Name) { return $null -ne (Get-Command $Name -ErrorAction SilentlyContinue) }

    function Resolve-AbsPath([string]$Path) {
        return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    }

    function Test-Native([string]$File, [string[]]$Arguments) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $File @Arguments *> $null
            $ok = ($LASTEXITCODE -eq 0)
            $global:LASTEXITCODE = 0
            return $ok
        } catch {
            return $false
        } finally {
            $ErrorActionPreference = $prev
        }
    }

    function Test-LocalEndpoint([string]$Url) {
        try {
            Invoke-WebRequest -Uri $Url -TimeoutSec 1 -UseBasicParsing | Out-Null
            return $true
        } catch {
            return $false
        }
    }

    function Prompt-Line([string]$Prompt, [string]$Default) {
        if ($Yes) { return $Default }
        $suffix = if ($Default) { " [$Default]" } else { "" }
        $reply = Read-Host "$Prompt$suffix"
        if ([string]::IsNullOrWhiteSpace($reply)) { return $Default }
        return $reply.Trim()
    }

    # Interactive arrow-key menu returning 0-based index, or -1 on Back (Left/Backspace/B).
    $script:Breadcrumb = ""
    function Select-Menu([string]$Title, [string[]]$Items, [int]$Selected = 0, [bool]$AllowBack = $false) {
        $hint = "Up/Down move"
        if ($AllowBack) { $hint += " · Left/B back" }
        $hint += " · Right/Enter confirm · Q/Ctrl+C quit"
        $totalLines = $Items.Count + 3
        $first = $true
        $origCursor = [Console]::CursorVisible
        try {
            [Console]::CursorVisible = $false
            while ($true) {
                if (-not $first) {
                    $top = [Math]::Max(0, [Console]::CursorTop - $totalLines)
                    [Console]::SetCursorPosition(0, $top)
                }
                $first = $false
                if ($script:Breadcrumb) {
                    Write-Host $script:Breadcrumb -ForegroundColor DarkGray
                } else {
                    Write-Host ""
                }
                Write-Host $Title
                for ($i = 0; $i -lt $Items.Count; $i++) {
                    if ($i -eq $Selected) {
                        Write-Host ("  > " + $Items[$i]).PadRight([Console]::WindowWidth - 1) -ForegroundColor Cyan
                    } else {
                        Write-Host ("    " + $Items[$i]).PadRight([Console]::WindowWidth - 1)
                    }
                }
                Write-Host ("  " + $hint).PadRight([Console]::WindowWidth - 1) -ForegroundColor DarkGray

                $key = [Console]::ReadKey($true)
                switch ($key.Key) {
                    "UpArrow" { $Selected = ($Selected - 1 + $Items.Count) % $Items.Count }
                    "DownArrow" { $Selected = ($Selected + 1) % $Items.Count }
                    "K" { $Selected = ($Selected - 1 + $Items.Count) % $Items.Count }
                    "J" { $Selected = ($Selected + 1) % $Items.Count }
                    "Enter" { return $Selected }
                    "RightArrow" { return $Selected }
                    "LeftArrow" { if ($AllowBack) { return -1 } }
                    "Backspace" { if ($AllowBack) { return -1 } }
                    "B" { if ($AllowBack) { return -1 } }
                    "Q" { throw "Cancelled by user." }
                }
            }
        } finally {
            if (-not $first) {
                $top = [Math]::Max(0, [Console]::CursorTop - $totalLines)
                $blank = " " * ([Math]::Max(1, [Console]::WindowWidth - 1))
                [Console]::SetCursorPosition(0, $top)
                for ($i = 0; $i -lt $totalLines; $i++) { Write-Host $blank }
                [Console]::SetCursorPosition(0, $top)
            }
            [Console]::CursorVisible = $origCursor
        }
    }

    function Run-Cmd([string]$File, [string[]]$Arguments) {
        if ($DryRun) {
            Write-Host "[dry-run] $File $($Arguments -join ' ')"
            return
        }
        & $File @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "Command failed ($LASTEXITCODE): $File $($Arguments -join ' ')"
        }
    }

    function Resolve-LatestTag {
        $headers = @{ "Accept" = "application/vnd.github+json"; "User-Agent" = "lmao-installer" }
        $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/$RepoSlug/releases/latest" -Headers $headers -TimeoutSec 60
        if (-not $rel.tag_name -or $rel.tag_name -notmatch '^v?[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$') {
            throw "Could not determine a valid stable GitHub Release tag."
        }
        return $rel.tag_name
    }

    # ---------- Detection ----------
    $Arch = $env:PROCESSOR_ARCHITECTURE
    $HasDocker = $false
    $HasCompose = $false
    $HasGpu = $false
    $HasHostOllama = Test-LocalEndpoint "http://127.0.0.1:11434/api/tags"
    $HasHostLlamaCpp = Test-LocalEndpoint "http://127.0.0.1:8080/health"
    $HasGit = Has-Cmd "git"
    $HasUv = Has-Cmd "uv"
    $HasPython = Has-Cmd "python"

    $DockerRuntimes = ""
    if (Has-Cmd "docker") {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $DockerRuntimes = (docker info --format '{{json .Runtimes}}' 2>$null)
            if ($LASTEXITCODE -eq 0) {
                $HasDocker = $true
                $HasCompose = Test-Native "docker" @("compose", "version")
            }
            $global:LASTEXITCODE = 0
        } catch {
            $HasDocker = $false
        } finally {
            $ErrorActionPreference = $prev
        }
    }
    if ($HasDocker -and (Has-Cmd "nvidia-smi") -and (Test-Native "nvidia-smi" @())) {
        if ($DockerRuntimes -match '"nvidia"') { $HasGpu = $true }
    }

    Write-Step "Detected environment"
    Write-Host "  OS/Arch:     Windows ($Arch)"
    Write-Host "  Docker:      $HasDocker (Compose v2: $HasCompose)"
    Write-Host "  NVIDIA GPU:  $HasGpu"
    Write-Host "  Host Ollama: $HasHostOllama | Host llama.cpp: $HasHostLlamaCpp"
    Write-Host "  Tools:       git=$HasGit uv=$HasUv python=$HasPython"
    Write-Host ""

    $Recommended = "prebuilt"
    if ($HasDocker -and (-not $HasHostOllama) -and $HasCompose -and $HasGit) { $Recommended = "compose" }
    elseif ((-not $HasDocker) -and $HasUv) { $Recommended = "local" }

    $FixedMode = $Mode
    $FixedSurface = $Surface
    $FixedRegistry = $Registry
    $FixedRuntime = $Runtime
    $FixedGpu = $Gpu

    if (-not $Yes -and -not [Console]::IsInputRedirected) {
        $step = 0
        $defRt = if ($HasHostOllama -or $HasHostLlamaCpp) { "host" } else { "none" }
        function Set-Breadcrumb([int]$UpTo) {
            $parts = @()
            if ($UpTo -ge 1 -and $Mode) { $parts += $Mode }
            if ($UpTo -ge 2 -and $Surface) { $parts += $(if ($Surface -eq "web") { "gui" } else { $Surface }) }
            if ($UpTo -ge 3) {
                if ($Mode -eq "prebuilt" -and $Registry) { $parts += $Registry }
                elseif ($Mode -ne "prebuilt" -and $Dir) { $parts += $Dir }
            }
            if ($UpTo -ge 4 -and $Mode -eq "compose" -and $Runtime) { $parts += $Runtime }
            if ($UpTo -ge 5 -and $Mode -eq "compose" -and $Runtime -in @("ollama", "llamacpp")) {
                $parts += $(if ($Gpu -eq "1") { "gpu" } else { "cpu" })
            }
            $script:Breadcrumb = if ($parts.Count -gt 0) { "Selected: " + ($parts -join " · ") } else { "" }
        }
        $idx = 0
        while ($true) {
            switch ($step) {
                0 {
                    if ($FixedMode) { $Mode = $FixedMode; $step = 1; continue }
                    Set-Breadcrumb 0
                    $modeKeys = @($Recommended) + (@("prebuilt", "compose", "local") | Where-Object { $_ -ne $Recommended })
                    $modeLabels = @()
                    $mSel = 0
                    for ($i = 0; $i -lt $modeKeys.Count; $i++) {
                        $mk = $modeKeys[$i]
                        $tag = if ($i -eq 0) { " (recommended)" } else { "" }
                        if ($Mode -eq $mk) { $mSel = $i }
                        $desc = switch ($mk) {
                            "prebuilt" { "prebuilt - Run ready multi-arch Docker image$tag" }
                            "compose"  { "compose  - Clone repo and run via Docker Compose$tag" }
                            "local"    { "local    - Clone repo and run locally with uv$tag" }
                        }
                        $modeLabels += $desc
                    }
                    $idx = Select-Menu "Installation mode:" $modeLabels $mSel $false
                    $Mode = $modeKeys[$idx]
                    $step = 1
                }
                1 {
                    if ($FixedSurface) { $Surface = $FixedSurface; $step = 2; continue }
                    Set-Breadcrumb 1
                    $sDef = if ($Surface -eq "cli") { 1 } else { 0 }
                    $idx = Select-Menu "Interface:" @(
                        "gui - Browser UI on http://127.0.0.1:2866 (recommended)",
                        "cli - Headless CLI runner"
                    ) $sDef $true
                    if ($idx -eq -1) { $step = 0; continue }
                    $Surface = @("web", "cli")[$idx]
                    $step = 2
                }
                2 {
                    if ($Mode -eq "prebuilt") {
                        if ($FixedRegistry) { $Registry = $FixedRegistry; $step = 5; continue }
                        Set-Breadcrumb 2
                        $rDef = if ($Registry -eq "ghcr") { 1 } else { 0 }
                        $idx = Select-Menu "Container registry:" @(
                            "dockerhub - $DockerHubImage (recommended)",
                            "ghcr      - $GhcrImage"
                        ) $rDef $true
                        if ($idx -eq -1) { $step = 1; continue }
                        $Registry = @("dockerhub", "ghcr")[$idx]
                        $step = 5
                    } else {
                        Set-Breadcrumb 2
                        if ($script:Breadcrumb) { Write-Host $script:Breadcrumb -ForegroundColor DarkGray }
                        $Dir = Prompt-Line "Install directory" $Dir
                        $step = if ($Mode -eq "compose") { 3 } else { 5 }
                    }
                }
                3 {
                    if ($FixedRuntime) { $Runtime = $FixedRuntime; $step = 4; continue }
                    Set-Breadcrumb 3
                    $rtKeys = @($defRt) + (@("host", "ollama", "llamacpp", "none") | Where-Object { $_ -ne $defRt })
                    $rtLabels = @()
                    $rtSel = 0
                    for ($i = 0; $i -lt $rtKeys.Count; $i++) {
                        $rk = $rtKeys[$i]
                        $tag = if ($i -eq 0) { " (recommended)" } else { "" }
                        if ($Runtime -eq $rk) { $rtSel = $i }
                        $desc = switch ($rk) {
                            "host"     { "host     - Use Ollama or llama.cpp running on host$tag" }
                            "ollama"   { "ollama   - Start bundled Ollama container$tag" }
                            "llamacpp" { "llamacpp - Start bundled llama.cpp container$tag" }
                            "none"     { "none     - Configure providers later in Settings$tag" }
                        }
                        $rtLabels += $desc
                    }
                    $idx = Select-Menu "LLM runtime:" $rtLabels $rtSel $true
                    if ($idx -eq -1) { $step = 2; continue }
                    $Runtime = $rtKeys[$idx]
                    $step = 4
                }
                4 {
                    if ($Runtime -in @("ollama", "llamacpp")) {
                        if (-not $FixedGpu) {
                            Set-Breadcrumb 4
                            if ($HasGpu) {
                                $gpuKeys = @("1", "0")
                                $gpuLabels = @(
                                    "yes - Use NVIDIA GPU via Container Toolkit (recommended)",
                                    "no  - CPU only"
                                )
                                $gSel = if ($Gpu -eq "0") { 1 } else { 0 }
                            } else {
                                $gpuKeys = @("0", "1")
                                $gpuLabels = @(
                                    "no  - CPU only (recommended)",
                                    "yes - Use NVIDIA GPU via Container Toolkit"
                                )
                                $gSel = if ($Gpu -eq "1") { 1 } else { 0 }
                            }
                            $idx = Select-Menu "Enable NVIDIA GPU?" $gpuLabels $gSel $true
                            if ($idx -eq -1) { $step = 3; continue }
                            $Gpu = $gpuKeys[$idx]
                        }
                        if ($Runtime -eq "llamacpp" -and -not $ModelsDir) {
                            $ModelsDir = Prompt-Line "Path to GGUF models directory" ""
                            if (-not $ModelsDir) { throw "-ModelsDir is required for llama.cpp" }
                        }
                        if ($Runtime -eq "ollama" -and -not $PullModel) {
                            $PullModel = Prompt-Line "Ollama model to pull now (blank to skip)" ""
                        }
                    }
                    $step = 5
                }
                5 {
                    Set-Breadcrumb 5
                    $idx = Select-Menu "Ready to install?" @(
                        "Start installation",
                        "Go back and change options"
                    ) 0 $true
                    if ($idx -eq -1 -or $idx -eq 1) {
                        $step = if ($Mode -eq "compose") { 3 } elseif ($Mode -eq "prebuilt") { 2 } else { 1 }
                        continue
                    }
                    break
                }
            }
            if ($step -eq 5 -and $idx -eq 0) { break }
        }
    } else {
        if (-not $Mode) { $Mode = $Recommended }
        if (-not $Surface) { $Surface = "web" }
        if (-not $Registry) { $Registry = "dockerhub" }
        if ($Mode -eq "compose" -and -not $Runtime) {
            $Runtime = if ($HasHostOllama -or $HasHostLlamaCpp) { "host" } else { "none" }
        }
        if (-not $Runtime) { $Runtime = "none" }
        if ($Mode -eq "compose" -and $Runtime -in @("ollama", "llamacpp")) {
            if (-not $Gpu) { $Gpu = if ($HasGpu) { "1" } else { "0" } }
            if ($Runtime -eq "llamacpp" -and -not $ModelsDir) { throw "-ModelsDir is required for llama.cpp" }
        }
    }

    if (-not $Registry) { $Registry = "dockerhub" }
    $Image = if ($Registry -eq "ghcr") { $GhcrImage } else { $DockerHubImage }
    if ($Mode -ne "prebuilt") { $Dir = Resolve-AbsPath $Dir }
    if ($ModelsDir) { $ModelsDir = Resolve-AbsPath $ModelsDir }

    function Sync-RepoTag([string]$Tag) {
        if (Test-Path (Join-Path $Dir ".git")) {
            if (-not $DryRun) {
                $dirty = (git -C $Dir status --porcelain --untracked-files=no 2>$null)
                if ($dirty) {
                    throw "$Dir has local changes; commit/stash them or choose another -Dir."
                }
            }
            Write-Step "Checking out $Tag in $Dir"
            if (-not (Test-Native "git" @("-C", $Dir, "rev-parse", "-q", "--verify", "refs/tags/$Tag"))) {
                Run-Cmd "git" @("-C", $Dir, "fetch", "--depth", "1", "origin", "refs/tags/${Tag}:refs/tags/${Tag}")
            }
            Run-Cmd "git" @("-C", $Dir, "checkout", "--detach", $Tag)
        } else {
            Write-Step "Cloning $RepoUrl ($Tag) into $Dir"
            Run-Cmd "git" @("clone", "--branch", $Tag, "--depth", "1", $RepoUrl, $Dir)
        }
    }

    function Get-PrebuiltAssets([string]$Tag) {
        if ($DryRun) {
            Write-Host "[dry-run] Fetch lmao-assets-$Tag.tar.gz, verify SHA-256, replace $Dir\static"
            return
        }
        $TarExe = if ($env:SystemRoot) { Join-Path $env:SystemRoot "System32\tar.exe" } else { "tar" }
        if ($env:SystemRoot -and -not (Test-Path $TarExe)) { throw "Windows tar.exe not found at $TarExe" }

        $archiveUrl = "https://github.com/$RepoSlug/releases/download/$Tag/lmao-assets-$Tag.tar.gz"
        $sumUrl = "$archiveUrl.sha256"
        $tmp = Join-Path $env:TEMP ("lmao-assets-" + [guid]::NewGuid())
        New-Item -ItemType Directory -Path $tmp | Out-Null
        try {
            $archivePath = Join-Path $tmp "assets.tar.gz"
            $sumPath = Join-Path $tmp "assets.tar.gz.sha256"
            Write-Step "Downloading prebuilt frontend assets ($Tag)"
            $headers = @{ "User-Agent" = "lmao-installer" }
            Invoke-WebRequest -Uri $archiveUrl -OutFile $archivePath -Headers $headers -TimeoutSec 60 -UseBasicParsing
            Invoke-WebRequest -Uri $sumUrl -OutFile $sumPath -Headers $headers -TimeoutSec 60 -UseBasicParsing

            $expected = ((Get-Content $sumPath -Raw).Trim() -split "\s+")[0].ToLower()
            if ($expected -notmatch '^[0-9a-f]{64}$') { throw "Invalid SHA-256 checksum format in $sumUrl." }
            $actual = (Get-FileHash -Algorithm SHA256 -Path $archivePath).Hash.ToLower()
            if ($expected -ne $actual) { throw "SHA-256 mismatch for lmao-assets-$Tag.tar.gz" }
            Write-Step "SHA-256 verified."

            $stageDir = Join-Path $tmp "static"
            New-Item -ItemType Directory -Path $stageDir | Out-Null
            Run-Cmd $TarExe @("-xzf", $archivePath, "-C", $stageDir)
            $staticDir = Join-Path $Dir "static"
            New-Item -ItemType Directory -Force -Path $staticDir | Out-Null
            $copied = $false
            foreach ($sub in @("css", "js", "vendor", "fonts")) {
                $src = Join-Path $stageDir $sub
                if (Test-Path $src -PathType Container) {
                    $dst = Join-Path $staticDir $sub
                    if (Test-Path $dst) { Remove-Item -Recurse -Force -Path $dst }
                    Move-Item -Path $src -Destination $dst
                    $copied = $true
                }
            }
            if (-not $copied) { throw "Unexpected asset archive layout (expected css/, js/, ... at root)." }
        } finally {
            Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
        }
    }

    switch ($Mode) {
        "prebuilt" {
            if (-not $HasDocker -and -not $DryRun) {
                throw "Docker Desktop is required for prebuilt mode: https://docs.docker.com/get-docker/"
            }
            Write-Step "Pulling $Image (multi-arch: Docker picks amd64/arm64 automatically)"
            Run-Cmd "docker" @("pull", $Image)
            if ($Surface -eq "web") {
                if ($DryRun) {
                    Write-Host "[dry-run] Replace existing lmao container if present (preserving volume lmao_data)"
                } else {
                    $prev = $ErrorActionPreference
                    $ErrorActionPreference = "Continue"
                    try {
                        $owner = (docker container inspect -f '{{ index .Config.Labels "io.github.kvitkx.lmao.installer" }}' lmao 2>$null)
                        $exists = ($LASTEXITCODE -eq 0)
                        $global:LASTEXITCODE = 0
                    } finally {
                        $ErrorActionPreference = $prev
                    }
                    if ($exists) {
                        if (-not $owner) { throw "A container named 'lmao' exists but was not created by this installer; remove it manually." }
                        Write-Step "Replacing existing 'lmao' container (data volume lmao_data is preserved)"
                        Run-Cmd "docker" @("rm", "-f", "lmao")
                    }
                }
                Write-Step "Starting lmao web UI on http://127.0.0.1:2866"
                Run-Cmd "docker" @(
                    "run", "-d", "--name", "lmao", "--label", "io.github.kvitkx.lmao.installer=1", "--restart", "unless-stopped",
                    "--cap-drop=ALL", "--security-opt", "no-new-privileges", "--pids-limit", "128",
                    "-p", "127.0.0.1:2866:5000",
                    "-v", "lmao_data:/app/data",
                    $Image
                )
                Write-Step "Open http://127.0.0.1:2866"
            } else {
                Write-Step "Run the headless CLI with:"
                Write-Host "  docker run --rm -v `"`${PWD}:/work`" -w /work -e LMAO_DATA_DIR=/work/data $Image python cli.py --help"
            }
        }
        "compose" {
            if ((-not $HasGit -or -not $HasCompose) -and -not $DryRun) {
                throw "git and Docker Compose v2 are required for compose mode."
            }
            $tag = if ($DryRun) { "<latest-tag>" } else { Resolve-LatestTag }
            Sync-RepoTag $tag
            # Mirrors scripts/compose-files.sh overlay selection.
            $composeFiles = @("-f", (Join-Path $Dir "compose.yaml"), "-f", (Join-Path $Dir "compose.prod.yaml"))
            if ($Runtime -eq "ollama") {
                if (-not (Test-Native "docker" @("volume", "inspect", "ollama"))) {
                    Write-Step "Creating external Docker volume 'ollama'"
                    Run-Cmd "docker" @("volume", "create", "ollama")
                }
                $composeFiles += @("-f", (Join-Path $Dir "docker\compose.ollama.yaml"))
                if ($Gpu -eq "1") { $composeFiles += @("-f", (Join-Path $Dir "docker\compose.ollama-gpu.yaml")) }
            } elseif ($Runtime -eq "llamacpp") {
                $composeFiles += @("-f", (Join-Path $Dir "docker\compose.llamacpp.yaml"))
                if ($Gpu -eq "1") { $composeFiles += @("-f", (Join-Path $Dir "docker\compose.llamacpp-gpu.yaml")) }
            }
            $prevModelsDir = $env:MODELS_DIR
            try {
                if ($Runtime -eq "llamacpp") { $env:MODELS_DIR = $ModelsDir }
                if ($Surface -eq "web") {
                    Write-Step "Starting lmao with Docker Compose"
                    Run-Cmd "docker" (@("compose") + $composeFiles + @("up", "-d", "--build"))
                    if ($Runtime -eq "ollama" -and $PullModel) {
                        Write-Step "Pulling Ollama model $PullModel"
                        Run-Cmd "docker" (@("compose") + $composeFiles + @("exec", "ollama", "ollama", "pull", $PullModel))
                    }
                    Write-Step "Open http://127.0.0.1:2866"
                    Write-Step "Note: compose mode stores data in Docker volume 'lmao-prod_app_data' (separate from prebuilt's 'lmao_data')."
                } else {
                    $quotedCompose = ($composeFiles | ForEach-Object { if ($_ -match '\s') { "'$_'" } else { $_ } }) -join ' '
                    Write-Step "Run the headless CLI with:"
                    Write-Host "  docker compose $quotedCompose run --rm -v `"`${PWD}:/work`" -w /work -e LMAO_DATA_DIR=/work/data app python cli.py --help"
                }
            } finally {
                if ($Runtime -eq "llamacpp") {
                    if ($null -eq $prevModelsDir) { Remove-Item Env:MODELS_DIR -ErrorAction SilentlyContinue }
                    else { $env:MODELS_DIR = $prevModelsDir }
                }
            }
        }
        "local" {
            if ((-not $HasGit -or -not $HasUv) -and -not $DryRun) {
                throw "git and uv are required for local mode: https://docs.astral.sh/uv/"
            }
            $tag = if ($DryRun) { "<latest-tag>" } else { Resolve-LatestTag }
            Sync-RepoTag $tag
            Get-PrebuiltAssets $tag
            Write-Step "Installing locked Python dependencies with uv"
            Run-Cmd "uv" @("sync", "--locked", "--no-dev", "--project", $Dir)
            if ($Surface -eq "web") {
                Write-Step "Start the web UI with:"
                Write-Host "  cd '$Dir'; uv run --locked --no-dev flask --app app run --port 2866"
            } else {
                Write-Step "Run the headless CLI with:"
                Write-Host "  cd '$Dir'; uv run --locked --no-dev python cli.py --help"
            }
        }
    }
} @args
