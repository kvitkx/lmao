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
        [ValidateSet("", "ghcr", "dockerhub")]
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
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $RepoUrl = "https://github.com/kvitkx/lmao.git"
    $RepoSlug = "kvitkx/lmao"
    $GhcrImage = "ghcr.io/kvitkx/lmao:latest"
    $DockerHubImage = "docker.io/kvitkx/lmao:latest"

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
            Invoke-WebRequest -Uri $Url -TimeoutSec 2 -UseBasicParsing | Out-Null
            return $true
        } catch {
            return $false
        }
    }

    function Prompt-Choice([string]$Prompt, [string]$Default, [string[]]$Allowed = @()) {
        if ($Yes) { return $Default }
        $suffix = if ($Default) { " [$Default]" } else { "" }
        while ($true) {
            $reply = Read-Host "$Prompt$suffix"
            $val = if ([string]::IsNullOrWhiteSpace($reply)) { $Default } else { $reply.Trim() }
            if ($Allowed.Count -eq 0 -or $val -in $Allowed) { return $val }
            Write-Host "Invalid choice: $val. Please try again." -ForegroundColor Yellow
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
        $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/$RepoSlug/releases/latest"
        if (-not $rel.tag_name) { throw "Could not determine latest stable GitHub Release tag." }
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

    if (Has-Cmd "docker") {
        if (Test-Native "docker" @("info")) {
            $HasDocker = $true
            $HasCompose = Test-Native "docker" @("compose", "version")
        }
    }
    if ($HasDocker -and (Has-Cmd "nvidia-smi") -and (Test-Native "nvidia-smi" @())) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $runtimes = (docker info --format '{{json .Runtimes}}' 2>$null)
            if ($runtimes -match '"nvidia"') { $HasGpu = $true }
        } finally {
            $ErrorActionPreference = $prev
        }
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

    if (-not $Mode) {
        if (-not $Yes) {
            Write-Host "Choose installation mode (recommended: $Recommended):"
            Write-Host "  1) prebuilt - Run ready multi-arch Docker image (no clone)"
            Write-Host "  2) compose  - Clone repo and run via Docker Compose"
            Write-Host "  3) local    - Clone repo and run locally with uv (no Docker)"
        }
        $defNum = switch ($Recommended) { "compose" { "2" } "local" { "3" } default { "1" } }
        $choice = Prompt-Choice "Select [1-3]" $defNum @("1", "2", "3", "prebuilt", "compose", "local")
        $Mode = switch ($choice) {
            "1" { "prebuilt" } "prebuilt" { "prebuilt" }
            "2" { "compose" } "compose" { "compose" }
            "3" { "local" } "local" { "local" }
        }
    }

    if (-not $Surface) {
        if (-not $Yes) {
            Write-Host "Interface:"
            Write-Host "  1) web - Browser UI on http://127.0.0.1:2866 (default)"
            Write-Host "  2) cli - Headless CLI runner"
        }
        $sc = Prompt-Choice "Select [1-2]" "1" @("1", "2", "web", "cli")
        $Surface = if ($sc -in @("2", "cli")) { "cli" } else { "web" }
    }

    if ($Mode -eq "prebuilt" -and -not $Registry) {
        if (-not $Yes) {
            Write-Host "Container registry:"
            Write-Host "  1) ghcr      - $GhcrImage (default)"
            Write-Host "  2) dockerhub - $DockerHubImage (fallback)"
        }
        $choice = Prompt-Choice "Select [1-2]" "1" @("1", "2", "ghcr", "dockerhub")
        $Registry = switch ($choice) {
            "1" { "ghcr" } "ghcr" { "ghcr" }
            "2" { "dockerhub" } "dockerhub" { "dockerhub" }
        }
    }
    if (-not $Registry) { $Registry = "ghcr" }
    $Image = if ($Registry -eq "dockerhub") { $DockerHubImage } else { $GhcrImage }

    if ($Mode -ne "prebuilt") {
        $Dir = Resolve-AbsPath (Prompt-Choice "Install directory" $Dir)
    }

    if ($Mode -eq "compose" -and -not $Runtime) {
        $defRtNum = if ($HasHostOllama -or $HasHostLlamaCpp) { "1" } else { "4" }
        if (-not $Yes) {
            Write-Host "LLM runtime:"
            Write-Host "  1) host     - Use Ollama or llama.cpp running on host"
            Write-Host "  2) ollama   - Start bundled Ollama container"
            Write-Host "  3) llamacpp - Start bundled llama.cpp container"
            Write-Host "  4) none     - Configure providers later in Settings"
        }
        $rc = Prompt-Choice "Select [1-4]" $defRtNum @("1", "2", "3", "4", "host", "ollama", "llamacpp", "none")
        $Runtime = switch ($rc) {
            "1" { "host" } "host" { "host" }
            "2" { "ollama" } "ollama" { "ollama" }
            "3" { "llamacpp" } "llamacpp" { "llamacpp" }
            "4" { "none" } "none" { "none" }
        }
    }
    if (-not $Runtime) { $Runtime = "none" }

    if ($Mode -eq "compose" -and $Runtime -in @("ollama", "llamacpp")) {
        if (-not $Gpu) {
            $defGpu = if ($HasGpu) { "1" } else { "0" }
            $Gpu = Prompt-Choice "Enable NVIDIA GPU? (0/1)" $defGpu @("0", "1")
        }
        if ($Gpu -notin @("0", "1")) { throw "Invalid GPU value: $Gpu (use 0 or 1)" }
        if ($Runtime -eq "llamacpp" -and -not $ModelsDir) {
            $ModelsDir = Prompt-Choice "Path to GGUF models directory" ""
            if (-not $ModelsDir) { throw "-ModelsDir is required for llama.cpp" }
        }
        if ($Runtime -eq "ollama" -and -not $PullModel -and -not $Yes) {
            $PullModel = Prompt-Choice "Ollama model to pull now (blank to skip)" ""
        }
    }
    if ($ModelsDir) { $ModelsDir = Resolve-AbsPath $ModelsDir }

    function Sync-RepoTag([string]$Tag) {
        if (Test-Path (Join-Path $Dir ".git")) {
            Write-Step "Checking out $Tag in $Dir"
            Run-Cmd "git" @("-C", $Dir, "fetch", "--depth", "1", "origin", "refs/tags/${Tag}:refs/tags/${Tag}")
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
            Invoke-WebRequest -Uri $archiveUrl -OutFile $archivePath -UseBasicParsing
            Invoke-WebRequest -Uri $sumUrl -OutFile $sumPath -UseBasicParsing

            $expected = ((Get-Content $sumPath -Raw).Trim() -split "\s+")[0].ToLower()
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
                if (Test-Path $src) {
                    $dst = Join-Path $staticDir $sub
                    New-Item -ItemType Directory -Force -Path $dst | Out-Null
                    Copy-Item -Path (Join-Path $src "*") -Destination $dst -Recurse -Force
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
                } elseif (Test-Native "docker" @("container", "inspect", "lmao")) {
                    $owner = (docker container inspect -f '{{ index .Config.Labels "io.github.kvitkx.lmao.installer" }}' lmao 2>$null)
                    if (-not $owner) { throw "A container named 'lmao' exists but was not created by this installer; remove it manually." }
                    Write-Step "Replacing existing 'lmao' container (data volume lmao_data is preserved)"
                    Run-Cmd "docker" @("rm", "-f", "lmao")
                }
                Write-Step "Starting lmao web UI on http://127.0.0.1:2866"
                Run-Cmd "docker" @(
                    "run", "-d", "--name", "lmao", "--label", "io.github.kvitkx.lmao.installer=1", "--restart", "unless-stopped",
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
                $env:MODELS_DIR = $ModelsDir
                $composeFiles += @("-f", (Join-Path $Dir "docker\compose.llamacpp.yaml"))
                if ($Gpu -eq "1") { $composeFiles += @("-f", (Join-Path $Dir "docker\compose.llamacpp-gpu.yaml")) }
            }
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
                Write-Step "Run the headless CLI with:"
                Write-Host "  docker compose $($composeFiles -join ' ') run --rm -v `"`${PWD}:/work`" -w /work -e LMAO_DATA_DIR=/work/data app python cli.py --help"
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
                Write-Host "  cd `"$Dir`"; uv run --locked --no-dev flask --app app run --port 2866"
            } else {
                Write-Step "Run the headless CLI with:"
                Write-Host "  cd `"$Dir`"; uv run --locked --no-dev python cli.py --help"
            }
        }
    }
} @args
