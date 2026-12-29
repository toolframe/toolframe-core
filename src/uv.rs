use std::{
    env,
    ffi::OsStr,
    fs,
    io::{self, IsTerminal, Read, Write},
    path::{Path, PathBuf},
    process::Stdio,
    time::{Duration, Instant},
};

use anyhow::{Context, Result, anyhow, bail};
use flate2::read::GzDecoder;
use reqwest::{Client, redirect::Policy};
use sha2::{Digest, Sha256};
use tokio::time;
use tracing::info;
use zip::ZipArchive;

#[cfg(unix)]
use std::fs::OpenOptions;

const RELEASE_MANIFEST: &str = include_str!("../uv-release-manifest.txt");
const UV_RELEASE_BASE_URL: &str = "https://github.com/astral-sh/uv/releases/download";
const MINIMUM_UV_VERSION: (u64, u64, u64) = (0, 12, 1);
const UV_WITH_PYTHON_3_14_7_DOWNLOAD: (u64, u64, u64) = (0, 12, 2);
const MAXIMUM_UV_VERSION_EXCLUSIVE: (u64, u64, u64) = (0, 15, 0);
const VERSION_CHECK_TIMEOUT: Duration = Duration::from_secs(30);
const DOWNLOAD_STALL_TIMEOUT: Duration = Duration::from_secs(30);
const MAX_ARCHIVE_BYTES: u64 = 256 * 1024 * 1024;
const MAX_EXECUTABLE_BYTES: u64 = 256 * 1024 * 1024;
const PROGRESS_WIDTH: usize = 30;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ArchiveKind {
    TarGz,
    Zip,
}

impl ArchiveKind {
    const fn extension(self) -> &'static str {
        match self {
            Self::TarGz => "tar.gz",
            Self::Zip => "zip",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct UvRelease {
    target: String,
    version: String,
    archive_sha256: String,
    executable_sha256: String,
}

impl UvRelease {
    fn archive_kind(&self) -> ArchiveKind {
        if self.target.ends_with("-pc-windows-msvc") {
            ArchiveKind::Zip
        } else {
            ArchiveKind::TarGz
        }
    }

    fn archive_name(&self) -> String {
        format!("uv-{}.{}", self.target, self.archive_kind().extension())
    }

    fn archive_member(&self) -> String {
        match self.archive_kind() {
            ArchiveKind::TarGz => format!("uv-{}/uv", self.target),
            ArchiveKind::Zip => "uv.exe".to_owned(),
        }
    }

    fn download_url(&self) -> String {
        format!(
            "{}/{}/{}",
            UV_RELEASE_BASE_URL,
            self.version,
            self.archive_name()
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UvSource {
    Configured,
    Managed,
    Downloaded,
    Path,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedUv {
    pub path: PathBuf,
    pub version: String,
    pub source: UvSource,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct UvBuild {
    version: String,
    target: Option<String>,
    semantic_version: (u64, u64, u64),
}

/// Prefer a compatible configured/PATH executable, then the verified managed
/// release. Only Toolframe's managed copy must match the exact download pin.
pub async fn resolve(
    explicit: Option<&Path>,
    runtime_root: &Path,
    offline: bool,
    bootstrap_python: Option<&str>,
) -> Result<ResolvedUv> {
    let release = release_for_current_target()?;
    let search_path = env::var_os("PATH");
    // A custom catalog can provide newer Python builds to older uv.
    let bootstrap_python =
        bootstrap_python.filter(|_| env::var_os("UV_PYTHON_DOWNLOADS_JSON_URL").is_none());
    resolve_with_path(
        explicit,
        runtime_root,
        offline,
        search_path.as_deref(),
        release.as_ref(),
        bootstrap_python,
    )
    .await
}

async fn resolve_with_path(
    explicit: Option<&Path>,
    runtime_root: &Path,
    offline: bool,
    search_path: Option<&OsStr>,
    release: Option<&UvRelease>,
    bootstrap_python: Option<&str>,
) -> Result<ResolvedUv> {
    if let Some(path) = explicit {
        return inspect_candidate(path, None, UvSource::Configured, bootstrap_python)
            .await
            .context("cannot use the configured UV executable");
    }

    let executable_name = if cfg!(windows) { "uv.exe" } else { "uv" };
    let managed_uv = runtime_root.join(executable_name);
    if let Some(candidate) =
        matching_path_candidate(executable_name, search_path, &managed_uv, bootstrap_python).await
    {
        return Ok(candidate);
    }
    let managed_problem = match fs::symlink_metadata(&managed_uv) {
        Ok(metadata) if metadata.is_dir() => {
            bail!(
                "the managed UV path {} is a directory; move it aside so toolframe can install the pinned executable",
                managed_uv.display()
            );
        }
        Ok(_) => match inspect_candidate(&managed_uv, release, UvSource::Managed, None).await {
            Ok(candidate) => return Ok(candidate),
            Err(error) => Some(error),
        },
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => {
            return Err(error).with_context(|| {
                format!("could not inspect managed UV at {}", managed_uv.display())
            });
        }
    };

    if let Some(release) = release {
        if offline {
            let reason = managed_problem
                .as_ref()
                .map(|error| format!(" ({error:#})"))
                .unwrap_or_default();
            bail!(
                "no compatible UV was found on PATH and pinned UV {} for {} is not available at {}{reason}; --offline prevents downloading it, so run once online or pass a compatible --uv-path",
                release.version,
                release.target,
                managed_uv.display()
            );
        }

        fs::create_dir_all(runtime_root).with_context(|| {
            format!(
                "could not create private runtime directory {}",
                runtime_root.display()
            )
        })?;
        if let Some(error) = managed_problem.as_ref() {
            info!(
                target: "toolframe::uv",
                reason = %format!("{error:#}"),
                "managed uv does not match the pinned release; downloading a replacement"
            );
        } else {
            info!(
                target: "toolframe::uv",
                version = %release.version,
                target_triple = %release.target,
                "managed uv is missing; downloading the pinned release"
            );
        }

        download_and_install(release, runtime_root, &managed_uv).await?;
        return inspect_candidate(&managed_uv, Some(release), UvSource::Downloaded, None)
            .await
            .context("the newly downloaded UV executable failed verification");
    }

    if let Some(error) = managed_problem {
        return Err(error).context("the managed UV executable is invalid");
    }
    bail!(
        "this platform has no pinned UV download; pass --uv-path, set TOOLFRAME_UV, or install a compatible uv on PATH"
    )
}

async fn matching_path_candidate(
    name: &str,
    search_path: Option<&OsStr>,
    managed_uv: &Path,
    bootstrap_python: Option<&str>,
) -> Option<ResolvedUv> {
    let managed_uv = managed_uv.canonicalize().ok();
    for directory in env::split_paths(search_path?) {
        let candidate = directory.join(name);
        // A PATH alias of the private copy must still pass managed integrity checks.
        if managed_uv.is_some() && candidate.canonicalize().ok() == managed_uv {
            continue;
        }
        if let Ok(candidate) =
            inspect_candidate(&candidate, None, UvSource::Path, bootstrap_python).await
        {
            return Some(candidate);
        }
    }
    None
}

fn supported_uv_range((major, minor, patch): (u64, u64, u64)) -> String {
    let (max_major, max_minor, max_patch) = MAXIMUM_UV_VERSION_EXCLUSIVE;
    format!(">={major}.{minor}.{patch},<{max_major}.{max_minor}.{max_patch}")
}

async fn inspect_candidate(
    path: &Path,
    release: Option<&UvRelease>,
    source: UvSource,
    bootstrap_python: Option<&str>,
) -> Result<ResolvedUv> {
    let path = validate_executable(path)?;
    if let Some(release) = release {
        let actual_sha256 = sha256_file(&path)?;
        if actual_sha256 != release.executable_sha256 {
            bail!(
                "UV executable checksum mismatch: expected {}, got {}",
                release.executable_sha256,
                actual_sha256
            );
        }
    }

    let output = time::timeout(
        VERSION_CHECK_TIMEOUT,
        crate::without_plugin_settings(&path)
            .arg("--version")
            .stdin(Stdio::null())
            .kill_on_drop(true)
            .output(),
    )
    .await
    .with_context(|| format!("timed out checking UV version at {}", path.display()))?
    .with_context(|| format!("could not run {} --version", path.display()))?;
    if !output.status.success() {
        bail!(
            "{} --version failed ({}): {}",
            path.display(),
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        );
    }

    let output = String::from_utf8(output.stdout).context("UV version output was not UTF-8")?;
    let build = parse_uv_version(&output)?;
    if let Some(release) = release {
        if build.version != release.version {
            bail!(
                "UV {} does not match pinned UV {}",
                build.version,
                release.version
            );
        }
        if build.target.as_deref() != Some(release.target.as_str()) {
            bail!(
                "UV {} reports target {}, expected {}",
                build.version,
                build.target.as_deref().unwrap_or("unknown"),
                release.target
            );
        }
    } else if !(MINIMUM_UV_VERSION..MAXIMUM_UV_VERSION_EXCLUSIVE).contains(&build.semantic_version)
    {
        bail!(
            "UV {} is unsupported. Toolframe requires a stable UV {}",
            build.version,
            supported_uv_range(MINIMUM_UV_VERSION),
        );
    } else if build.semantic_version < UV_WITH_PYTHON_3_14_7_DOWNLOAD
        && let Some(request) = bootstrap_python
    {
        // Match the interpreter search used by `uv venv` on a fresh Core bootstrap.
        let status = time::timeout(
            VERSION_CHECK_TIMEOUT,
            crate::bootstrap_command(&path)
                .args([
                    "--no-config",
                    "--offline",
                    "python",
                    "find",
                    "--no-project",
                    "--system",
                    request,
                ])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .kill_on_drop(true)
                .status(),
        )
        .await
        .with_context(|| format!("timed out looking for {request} with {}", path.display()))??;
        if !status.success() {
            bail!(
                "uv {} needs an installed {request}. Install that interpreter or use uv {} for its built-in download",
                build.version,
                supported_uv_range(UV_WITH_PYTHON_3_14_7_DOWNLOAD),
            );
        }
    }

    Ok(ResolvedUv {
        path,
        version: build.version,
        source,
    })
}

async fn download_and_install(
    release: &UvRelease,
    runtime_root: &Path,
    destination: &Path,
) -> Result<()> {
    let url = release.download_url();
    let client = Client::builder()
        .https_only(true)
        .redirect(Policy::limited(10))
        .connect_timeout(Duration::from_secs(30))
        .user_agent(concat!("toolframe/", env!("CARGO_PKG_VERSION")))
        .build()
        .context("could not initialize the built-in HTTPS client")?;
    let mut response = client
        .get(&url)
        .send()
        .await
        .with_context(|| format!("could not download {url}"))?
        .error_for_status()
        .with_context(|| format!("UV download returned an error for {url}"))?;
    let expected_size = response.content_length();
    if expected_size.is_some_and(|size| size > MAX_ARCHIVE_BYTES) {
        bail!(
            "UV archive is larger than the {} MiB safety limit",
            MAX_ARCHIVE_BYTES / 1024 / 1024
        );
    }

    let mut archive = tempfile::Builder::new()
        .prefix(".toolframe-uv-archive-")
        .suffix(&format!(".{}", release.archive_kind().extension()))
        .tempfile_in(runtime_root)
        .with_context(|| {
            format!(
                "could not create a UV download file in {}",
                runtime_root.display()
            )
        })?;

    let mut digest = Sha256::new();
    let mut downloaded = 0_u64;
    let mut progress = DownloadProgress::new(
        format!("uv {} ({})", release.version, release.target),
        expected_size,
    );

    while let Some(chunk) = time::timeout(DOWNLOAD_STALL_TIMEOUT, response.chunk())
        .await
        .context("UV download stalled for 30 seconds")?
        .context("could not read the UV download stream")?
    {
        downloaded = downloaded
            .checked_add(chunk.len() as u64)
            .ok_or_else(|| anyhow!("UV download size overflowed"))?;
        if downloaded > MAX_ARCHIVE_BYTES {
            bail!(
                "UV download exceeded the {} MiB safety limit",
                MAX_ARCHIVE_BYTES / 1024 / 1024
            );
        }
        archive
            .write_all(&chunk)
            .context("could not write the UV download")?;
        digest.update(&chunk);
        progress.update(downloaded);
    }
    archive
        .as_file_mut()
        .sync_all()
        .context("could not sync the downloaded UV archive")?;
    progress.finish(downloaded);

    let archive_sha256 = format!("{:x}", digest.finalize());
    if archive_sha256 != release.archive_sha256 {
        bail!(
            "downloaded UV archive checksum mismatch: expected {}, got {}",
            release.archive_sha256,
            archive_sha256
        );
    }

    let extracted = extract_uv(release, archive.path(), runtime_root)?;
    let executable_sha256 = sha256_file(extracted.path())?;
    if executable_sha256 != release.executable_sha256 {
        bail!(
            "extracted UV executable checksum mismatch: expected {}, got {}",
            release.executable_sha256,
            executable_sha256
        );
    }

    publish_executable(extracted.path(), runtime_root, destination)?;
    info!(
        target: "toolframe::uv",
        version = %release.version,
        target_triple = %release.target,
        destination = %destination.display(),
        "downloaded and installed verified uv"
    );
    Ok(())
}

fn extract_uv(
    release: &UvRelease,
    archive_path: &Path,
    runtime_root: &Path,
) -> Result<tempfile::NamedTempFile> {
    let mut extracted = tempfile::Builder::new()
        .prefix(".toolframe-uv-extract-")
        .tempfile_in(runtime_root)
        .with_context(|| {
            format!(
                "could not create a UV extraction file in {}",
                runtime_root.display()
            )
        })?;
    let member = release.archive_member();
    match release.archive_kind() {
        ArchiveKind::TarGz => {
            let archive = fs::File::open(archive_path).with_context(|| {
                format!("could not open verified archive {}", archive_path.display())
            })?;
            let mut archive = tar::Archive::new(GzDecoder::new(archive));
            let mut found = false;
            for entry in archive
                .entries()
                .context("could not read the verified UV tar archive")?
            {
                let mut entry = entry.context("could not read a verified UV tar entry")?;
                if entry
                    .path()
                    .context("verified UV archive contained an invalid path")?
                    != Path::new(&member)
                {
                    continue;
                }
                if found {
                    bail!("verified UV archive contains duplicate member {member}");
                }
                if !entry.header().entry_type().is_file() {
                    bail!("verified UV archive member {member} is not a regular file");
                }
                copy_bounded(&mut entry, extracted.as_file_mut(), &member)?;
                found = true;
            }
            if !found {
                bail!("verified UV archive did not contain {member}");
            }
        }
        ArchiveKind::Zip => {
            let archive = fs::File::open(archive_path).with_context(|| {
                format!("could not open verified archive {}", archive_path.display())
            })?;
            let mut archive =
                ZipArchive::new(archive).context("could not read the verified UV zip archive")?;
            let mut entry = archive
                .by_name(&member)
                .with_context(|| format!("verified UV archive did not contain {member}"))?;
            if !entry.is_file() {
                bail!("verified UV archive member {member} is not a regular file");
            }
            copy_bounded(&mut entry, extracted.as_file_mut(), &member)?;
        }
    }
    extracted
        .as_file_mut()
        .sync_all()
        .context("could not sync the extracted UV executable")?;
    Ok(extracted)
}

fn copy_bounded(reader: &mut impl Read, writer: &mut impl Write, member: &str) -> Result<()> {
    let mut limited = reader.take(MAX_EXECUTABLE_BYTES + 1);
    let written = io::copy(&mut limited, writer)
        .with_context(|| format!("could not extract verified UV archive member {member}"))?;
    if written > MAX_EXECUTABLE_BYTES {
        bail!(
            "verified UV archive member {member} exceeds the {} MiB safety limit",
            MAX_EXECUTABLE_BYTES / 1024 / 1024
        );
    }
    Ok(())
}

fn publish_executable(source: &Path, runtime_root: &Path, destination: &Path) -> Result<()> {
    if fs::symlink_metadata(destination).is_ok_and(|metadata| metadata.is_dir()) {
        bail!(
            "UV destination {} became a directory; refusing to replace it",
            destination.display()
        );
    }
    let staged = tempfile::Builder::new()
        .prefix(".toolframe-uv-install-")
        .tempfile_in(runtime_root)
        .with_context(|| {
            format!(
                "could not create a UV installation file in {}",
                runtime_root.display()
            )
        })?;
    fs::copy(source, staged.path()).with_context(|| {
        format!(
            "could not stage UV from {} to {}",
            source.display(),
            staged.path().display()
        )
    })?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        staged
            .as_file()
            .set_permissions(fs::Permissions::from_mode(0o755))
            .with_context(|| format!("could not make {} executable", staged.path().display()))?;
    }
    staged
        .as_file()
        .sync_all()
        .with_context(|| format!("could not sync staged UV at {}", staged.path().display()))?;
    let installed = staged
        .persist(destination)
        .map_err(|error| error.error)
        .with_context(|| {
            format!(
                "could not atomically install downloaded UV at {}",
                destination.display()
            )
        })?;
    installed
        .sync_all()
        .with_context(|| format!("could not sync installed UV at {}", destination.display()))?;

    #[cfg(unix)]
    OpenOptions::new()
        .read(true)
        .open(runtime_root)
        .and_then(|directory| directory.sync_all())
        .with_context(|| {
            format!(
                "could not sync UV installation directory {}",
                runtime_root.display()
            )
        })?;
    Ok(())
}

struct DownloadProgress {
    label: String,
    total: Option<u64>,
    started: Instant,
    last_draw: Option<Instant>,
    terminal: bool,
    next_percentage: u64,
    finished: bool,
}

impl DownloadProgress {
    fn new(label: String, total: Option<u64>) -> Self {
        let mut progress = Self {
            label,
            total,
            started: Instant::now(),
            last_draw: None,
            terminal: std::io::stderr().is_terminal(),
            next_percentage: 10,
            finished: false,
        };
        progress.draw(0, false);
        progress
    }

    fn update(&mut self, downloaded: u64) {
        let now = Instant::now();
        let should_draw = if self.terminal {
            self.last_draw
                .is_none_or(|last| now.duration_since(last) >= Duration::from_millis(100))
        } else if let Some(total) = self.total {
            let percentage = percentage(downloaded, total);
            if percentage >= 100 {
                false
            } else if percentage >= self.next_percentage {
                self.next_percentage = ((percentage / 10) + 1) * 10;
                true
            } else {
                false
            }
        } else {
            self.last_draw
                .is_none_or(|last| now.duration_since(last) >= Duration::from_secs(5))
        };
        if should_draw {
            self.draw(downloaded, false);
        }
    }

    fn finish(&mut self, downloaded: u64) {
        self.draw(downloaded, true);
        self.finished = true;
    }

    fn draw(&mut self, downloaded: u64, force_newline: bool) {
        let line =
            format_progress_line(&self.label, downloaded, self.total, self.started.elapsed());
        if self.terminal && !force_newline {
            eprint!("\r{line}");
            let _ = std::io::stderr().flush();
        } else if self.terminal {
            eprintln!("\r{line}");
        } else {
            eprintln!("{line}");
        }
        self.last_draw = Some(Instant::now());
    }
}

impl Drop for DownloadProgress {
    fn drop(&mut self) {
        if self.terminal && !self.finished {
            eprintln!();
        }
    }
}

fn format_progress_line(
    label: &str,
    downloaded: u64,
    total: Option<u64>,
    elapsed: Duration,
) -> String {
    let elapsed_seconds = elapsed.as_secs_f64();
    let bytes_per_second = if elapsed_seconds > 0.0 {
        downloaded as f64 / elapsed_seconds
    } else {
        0.0
    };
    let elapsed = format_duration(elapsed);

    if let Some(total) = total {
        let percentage = percentage(downloaded, total);
        let filled = ((downloaded.min(total) as u128 * PROGRESS_WIDTH as u128)
            / total.max(1) as u128) as usize;
        let bar = if filled >= PROGRESS_WIDTH {
            "=".repeat(PROGRESS_WIDTH)
        } else {
            format!(
                "{}>{}",
                "=".repeat(filled),
                ".".repeat(PROGRESS_WIDTH - filled - 1)
            )
        };
        let eta = if bytes_per_second > 0.0 && downloaded < total {
            format_duration(Duration::from_secs(
                ((total - downloaded) as f64 / bytes_per_second).ceil() as u64,
            ))
        } else if downloaded >= total {
            "00:00".to_owned()
        } else {
            "--:--".to_owned()
        };
        format!(
            "Downloading {label} [{bar}] {percentage:>3}% {}/{} {}/s elapsed {elapsed} ETA {eta}",
            format_bytes(downloaded),
            format_bytes(total),
            format_bytes(bytes_per_second as u64)
        )
    } else {
        format!(
            "Downloading {label} [size unknown] {} {}/s elapsed {elapsed} ETA unknown",
            format_bytes(downloaded),
            format_bytes(bytes_per_second as u64)
        )
    }
}

fn percentage(downloaded: u64, total: u64) -> u64 {
    ((downloaded.min(total) as u128 * 100) / total.max(1) as u128) as u64
}

fn format_bytes(bytes: u64) -> String {
    const MIB: f64 = 1024.0 * 1024.0;
    const KIB: f64 = 1024.0;
    if bytes as f64 >= MIB {
        format!("{:.1} MiB", bytes as f64 / MIB)
    } else if bytes as f64 >= KIB {
        format!("{:.1} KiB", bytes as f64 / KIB)
    } else {
        format!("{bytes} B")
    }
}

fn format_duration(duration: Duration) -> String {
    let seconds = duration.as_secs();
    let hours = seconds / 3600;
    let minutes = (seconds % 3600) / 60;
    let seconds = seconds % 60;
    if hours > 0 {
        format!("{hours:02}:{minutes:02}:{seconds:02}")
    } else {
        format!("{minutes:02}:{seconds:02}")
    }
}

fn validate_executable(path: &Path) -> Result<PathBuf> {
    let path = if path.is_absolute() {
        path.to_path_buf()
    } else {
        env::current_dir()
            .context("could not read current directory")?
            .join(path)
    };
    let metadata =
        fs::metadata(&path).with_context(|| format!("could not inspect {}", path.display()))?;
    if !metadata.is_file() {
        bail!("{} is not a file", path.display());
    }

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o111 == 0 {
            bail!("{} is not executable", path.display());
        }
    }

    Ok(path.canonicalize().unwrap_or(path))
}

fn parse_uv_version(output: &str) -> Result<UvBuild> {
    let mut parts = output.split_whitespace();
    if parts.next() != Some("uv") {
        bail!("unexpected UV version output: {}", output.trim());
    }
    let version = parts
        .next()
        .ok_or_else(|| anyhow!("UV version output did not include a version"))?;
    let semantic_version = parse_semantic_version(version)?;
    let target = output
        .split(|character: char| character.is_whitespace() || matches!(character, '(' | ')'))
        .find(|part| {
            part.ends_with("-apple-darwin")
                || part.ends_with("-unknown-linux-gnu")
                || part.ends_with("-unknown-linux-musl")
                || part.ends_with("-pc-windows-msvc")
        })
        .map(str::to_owned);
    Ok(UvBuild {
        version: version.to_owned(),
        target,
        semantic_version,
    })
}

fn parse_semantic_version(version: &str) -> Result<(u64, u64, u64)> {
    let components = version
        .split('.')
        .map(|component| {
            if component.is_empty() || !component.bytes().all(|byte| byte.is_ascii_digit()) {
                bail!(
                    "invalid UV version {version:?}; expected a stable major.minor.patch version"
                );
            }
            component
                .parse::<u64>()
                .with_context(|| format!("invalid UV version component {component:?}"))
        })
        .collect::<Result<Vec<_>>>()?;
    if components.len() != 3 {
        bail!("UV version must contain exactly major, minor, and patch components");
    }
    Ok((components[0], components[1], components[2]))
}

fn release_for_current_target() -> Result<Option<UvRelease>> {
    current_target().map(release_for_target).transpose()
}

pub fn current_target() -> Option<&'static str> {
    let target_environment = if cfg!(target_env = "musl") {
        "musl"
    } else if cfg!(target_env = "gnu") {
        "gnu"
    } else if cfg!(target_env = "msvc") {
        "msvc"
    } else {
        ""
    };
    target_for(env::consts::OS, env::consts::ARCH, target_environment)
}

fn target_for(os: &str, architecture: &str, target_environment: &str) -> Option<&'static str> {
    match (os, architecture, target_environment) {
        ("macos", "aarch64", _) => Some("aarch64-apple-darwin"),
        ("macos", "x86_64", _) => Some("x86_64-apple-darwin"),
        ("linux", "aarch64", "musl") => Some("aarch64-unknown-linux-musl"),
        ("linux", "x86_64", "musl") => Some("x86_64-unknown-linux-musl"),
        ("linux", "aarch64", _) => Some("aarch64-unknown-linux-gnu"),
        ("linux", "x86_64", _) => Some("x86_64-unknown-linux-gnu"),
        ("windows", "aarch64", _) => Some("aarch64-pc-windows-msvc"),
        ("windows", "x86_64", _) => Some("x86_64-pc-windows-msvc"),
        _ => None,
    }
}

fn release_for_target(target: &str) -> Result<UvRelease> {
    let mut matched = None;
    for (line_number, line) in RELEASE_MANIFEST.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let fields = line.split_whitespace().collect::<Vec<_>>();
        if fields.len() != 4 {
            bail!(
                "invalid UV release manifest line {}: expected target, version, archive SHA-256, and executable SHA-256",
                line_number + 1
            );
        }
        if fields[0] != target {
            continue;
        }
        if matched.is_some() {
            bail!("duplicate UV release manifest entry for {target}");
        }
        for (label, digest) in [("archive", fields[2]), ("executable", fields[3])] {
            if digest.len() != 64
                || !digest
                    .chars()
                    .all(|character| character.is_ascii_hexdigit())
            {
                bail!("invalid UV {label} SHA-256 in release manifest for {target}");
            }
        }
        parse_semantic_version(fields[1])?;
        matched = Some(UvRelease {
            target: fields[0].to_owned(),
            version: fields[1].to_owned(),
            archive_sha256: fields[2].to_ascii_lowercase(),
            executable_sha256: fields[3].to_ascii_lowercase(),
        });
    }
    matched.ok_or_else(|| anyhow!("UV release manifest does not support target {target}"))
}

fn sha256_file(path: &Path) -> Result<String> {
    let mut file = fs::File::open(path)
        .with_context(|| format!("could not open {} for checksum", path.display()))?;
    let mut digest = Sha256::new();
    let mut buffer = [0_u8; 64 * 1024];
    loop {
        let count = file
            .read(&mut buffer)
            .with_context(|| format!("could not read {} for checksum", path.display()))?;
        if count == 0 {
            break;
        }
        digest.update(&buffer[..count]);
    }
    Ok(format!("{:x}", digest.finalize()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manifest_pins_supported_platforms() {
        let arm = release_for_target("aarch64-apple-darwin").expect("read arm release");
        assert_eq!(arm.version, "0.13.7");
        assert_eq!(
            arm.archive_sha256,
            "81b811b57e4624df7ed3aac148e0359100d9962f3d9dce00aec533dc2e086731"
        );
        assert_eq!(
            arm.executable_sha256,
            "0f333833a6d011710d3edc0e45b55d3d934aef15bb83a25b29848c241ac513b4"
        );
        assert_eq!(
            arm.download_url(),
            "https://github.com/astral-sh/uv/releases/download/0.13.7/uv-aarch64-apple-darwin.tar.gz"
        );

        let intel = release_for_target("x86_64-apple-darwin").expect("read Intel release");
        assert_eq!(intel.version, "0.13.7");
        assert_eq!(
            intel.archive_sha256,
            "20c47e4c1f630b8abaff8c291fa9b9aa300fef92c4fbff95adf198b55287cda7"
        );
        assert_eq!(
            intel.executable_sha256,
            "b345904c70c5bb715cda5a58cb74b6c53158346e806258e270a774fdaa3d7739"
        );

        for target in [
            "aarch64-unknown-linux-gnu",
            "x86_64-unknown-linux-gnu",
            "aarch64-unknown-linux-musl",
            "x86_64-unknown-linux-musl",
            "aarch64-pc-windows-msvc",
            "x86_64-pc-windows-msvc",
        ] {
            let release = release_for_target(target).expect("read portable release");
            assert_eq!(release.version, "0.13.7");
            assert_eq!(release.archive_sha256.len(), 64);
            assert_eq!(release.executable_sha256.len(), 64);
        }
        let windows = release_for_target("x86_64-pc-windows-msvc").expect("read Windows release");
        assert_eq!(windows.archive_kind(), ArchiveKind::Zip);
        assert_eq!(windows.archive_member(), "uv.exe");
        assert_eq!(
            windows.download_url(),
            "https://github.com/astral-sh/uv/releases/download/0.13.7/uv-x86_64-pc-windows-msvc.zip"
        );
        assert!(release_for_target("powerpc-apple-darwin").is_err());
    }

    #[test]
    fn selects_uv_asset_for_supported_compile_targets() {
        assert_eq!(
            target_for("macos", "aarch64", ""),
            Some("aarch64-apple-darwin")
        );
        assert_eq!(
            target_for("linux", "x86_64", "gnu"),
            Some("x86_64-unknown-linux-gnu")
        );
        assert_eq!(
            target_for("linux", "aarch64", "musl"),
            Some("aarch64-unknown-linux-musl")
        );
        assert_eq!(
            target_for("windows", "x86_64", "gnu"),
            Some("x86_64-pc-windows-msvc")
        );
        assert_eq!(target_for("freebsd", "x86_64", ""), None);
    }

    #[test]
    fn parses_uv_version_and_target() {
        let build = parse_uv_version("uv 0.13.7 (316c827e0 2026-11-03 aarch64-apple-darwin)\n")
            .expect("parse official version output");
        assert_eq!(build.version, "0.13.7");
        assert_eq!(build.semantic_version, (0, 13, 7));
        assert_eq!(build.target.as_deref(), Some("aarch64-apple-darwin"));

        assert!(parse_uv_version("uv unknown").is_err());
        assert!(parse_uv_version("not-uv 0.13.7").is_err());
    }

    #[test]
    fn accepts_version_output_without_a_target_but_rejects_unstable_versions() {
        let build = parse_uv_version("uv 0.13.7 (Homebrew)\n").unwrap();
        assert_eq!(build.semantic_version, (0, 13, 7));
        assert_eq!(build.target, None);
        for version in [
            "0.13.7rc1",
            "0.13.7-dev",
            "0.13.7+local",
            "0.13.7.1",
            "0.12",
            "0..2",
            "nightly",
        ] {
            assert!(
                parse_uv_version(&format!("uv {version}")).is_err(),
                "{version}"
            );
        }
    }

    #[cfg(unix)]
    fn fake_uv(path: &Path, output: &str) {
        write_script(path, &format!("#!/bin/sh\nprintf '%s\\n' '{output}'\n"));
    }

    #[cfg(unix)]
    fn write_script(path: &Path, script: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        // A sibling test can fork while a writable fixture descriptor is open.
        // Write in a child so that descriptor cannot be inherited by other tests.
        let mut writer = std::process::Command::new("/bin/sh")
            .args(["-c", "cat > \"$1\" && chmod 755 \"$1\"", "write-fake-uv"])
            .arg(path)
            .stdin(Stdio::piped())
            .spawn()
            .expect("start fake uv writer");
        writer
            .stdin
            .take()
            .unwrap()
            .write_all(script.as_bytes())
            .expect("write fake uv script");
        assert!(writer.wait().expect("wait for fake uv writer").success());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn minimum_uv_requires_local_python_only_for_a_new_core_environment() {
        let directory = tempfile::tempdir().unwrap();
        let first = directory.path().join("first/uv");
        let second = directory.path().join("second/uv");
        let managed = directory.path().join("managed");
        let request = "cpython-3.14.7-macos-aarch64-none";
        write_script(
            &first,
            &format!(
                r#"#!/bin/sh
case "$*" in
    --version) echo 'uv 0.12.1' ;;
    '--no-config --offline python find --no-project --system {request}') test -f "$0.python" ;;
    *) exit 2 ;;
esac
"#
            ),
        );
        fake_uv(&second, "uv 0.12.2");
        let path = env::join_paths([first.parent().unwrap(), second.parent().unwrap()]).unwrap();
        let search = Some(path.as_os_str());
        let first_path = first.canonicalize().unwrap();

        let warm = resolve_with_path(None, &managed, true, search, None, None)
            .await
            .unwrap();
        assert_eq!(warm.path, first_path);
        let cold = resolve_with_path(None, &managed, true, search, None, Some(request))
            .await
            .unwrap();
        assert_eq!(cold.path, second.canonicalize().unwrap());

        let error = resolve_with_path(Some(&first), &managed, true, search, None, Some(request))
            .await
            .unwrap_err();
        assert!(format!("{error:#}").contains(&format!("needs an installed {request}")));
        assert!(format!("{error:#}").contains(">=0.12.2,<0.15.0"));

        fs::write(first.with_extension("python"), b"").unwrap();
        let cold = resolve_with_path(None, &managed, true, search, None, Some(request))
            .await
            .unwrap();
        assert_eq!(cold.path, first_path);
        assert!(!managed.exists());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn external_uv_accepts_supported_versions_without_official_hash_or_target() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("custom-uv");
        for version in [
            "0.12.1", "0.12.2", "0.12.8", "0.13.0", "0.13.7", "0.13.9", "0.14.0", "0.14.1",
        ] {
            fake_uv(&path, &format!("uv {version} (custom build)"));
            let resolved = inspect_candidate(&path, None, UvSource::Configured, None)
                .await
                .unwrap();
            assert_eq!(resolved.version, version);
        }
        for version in ["0.8.24", "0.12.0", "0.15.0", "1.0.0"] {
            fake_uv(&path, &format!("uv {version}"));
            let error = inspect_candidate(&path, None, UvSource::Configured, None)
                .await
                .unwrap_err();
            assert!(error.to_string().contains(">=0.12.1,<0.15.0"), "{error}");
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn configured_uv_overrides_path_and_invalid_configuration_fails_closed() {
        let directory = tempfile::tempdir().unwrap();
        let explicit = directory.path().join("renamed uv");
        let path_directory = directory.path().join("bin");
        fake_uv(&explicit, "uv 0.12.1");
        fake_uv(&path_directory.join("uv"), "uv 0.13.9");
        let managed_root = directory.path().join("managed");
        let release = release_for_target("aarch64-apple-darwin").unwrap();
        let resolved = resolve_with_path(
            Some(&explicit),
            &managed_root,
            true,
            Some(path_directory.as_os_str()),
            Some(&release),
            None,
        )
        .await
        .unwrap();
        assert_eq!(resolved.source, UvSource::Configured);
        assert_eq!(resolved.path, explicit.canonicalize().unwrap());
        assert!(!managed_root.exists());

        fake_uv(&explicit, "uv 0.12.0");
        let error = resolve_with_path(
            Some(&explicit),
            &managed_root,
            true,
            Some(path_directory.as_os_str()),
            Some(&release),
            None,
        )
        .await
        .unwrap_err();
        assert!(format!("{error:#}").contains("cannot use the configured UV executable"));
        assert!(format!("{error:#}").contains("UV 0.12.0 is unsupported"));
        assert!(!managed_root.exists());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn path_search_skips_invalid_candidates_and_reuses_the_first_compatible_one_offline() {
        let directory = tempfile::tempdir().unwrap();
        let bins: Vec<_> = ["missing", "broken", "old", "future", "first", "second"]
            .into_iter()
            .map(|name| directory.path().join(name))
            .collect();
        fake_uv(&bins[1].join("uv"), "not uv");
        fake_uv(&bins[2].join("uv"), "uv 0.12.0");
        fake_uv(&bins[3].join("uv"), "uv 0.15.0");
        fake_uv(&bins[4].join("uv"), "uv 0.14.0");
        fake_uv(&bins[5].join("uv"), "uv 0.14.1");
        let search_path = env::join_paths(&bins).unwrap();
        let managed_root = directory.path().join("managed");
        let release = release_for_target("aarch64-apple-darwin").unwrap();
        let resolved = resolve_with_path(
            None,
            &managed_root,
            true,
            Some(&search_path),
            Some(&release),
            None,
        )
        .await
        .unwrap();
        assert_eq!(resolved.source, UvSource::Path);
        assert_eq!(resolved.path, bins[4].join("uv").canonicalize().unwrap());
        assert!(!managed_root.exists());

        // An unusable private runtime must not block a valid external executable.
        fs::create_dir_all(managed_root.join("uv")).unwrap();
        assert_eq!(
            resolve_with_path(
                None,
                &managed_root,
                true,
                Some(&search_path),
                Some(&release),
                None,
            )
            .await
            .unwrap(),
            resolved
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn managed_fallback_remains_pinned_even_when_aliased_on_path() {
        use std::os::unix::fs::symlink;

        let directory = tempfile::tempdir().unwrap();
        let managed_root = directory.path().join("managed");
        let managed = managed_root.join("uv");
        fake_uv(&managed, "uv 0.13.7 (aarch64-apple-darwin)");
        let mut release = release_for_target("aarch64-apple-darwin").unwrap();
        release.executable_sha256 = sha256_file(&managed).unwrap();
        let old_bin = directory.path().join("old");
        fake_uv(&old_bin.join("uv"), "uv 0.12.0");
        let alias_bin = directory.path().join("alias");
        fs::create_dir_all(&alias_bin).unwrap();
        symlink(&managed, alias_bin.join("uv")).unwrap();
        let search_path = env::join_paths([&old_bin, &alias_bin, &managed_root]).unwrap();
        let resolved = resolve_with_path(
            None,
            &managed_root,
            true,
            Some(&search_path),
            Some(&release),
            None,
        )
        .await
        .unwrap();
        assert_eq!(resolved.source, UvSource::Managed);
        assert_eq!(resolved.path, managed.canonicalize().unwrap());

        fake_uv(&managed, "uv 0.13.7 (different build)");
        let error = resolve_with_path(
            None,
            &managed_root,
            true,
            Some(&search_path),
            Some(&release),
            None,
        )
        .await
        .unwrap_err()
        .to_string();
        assert!(error.contains("checksum mismatch"), "{error}");
        assert!(error.contains("--offline prevents downloading"), "{error}");
    }

    #[test]
    fn extracts_only_the_uv_executable_from_tar_gz() {
        use flate2::{Compression, write::GzEncoder};

        let directory = tempfile::tempdir().expect("create temp directory");
        let archive_path = directory.path().join("uv.tar.gz");
        let file = fs::File::create(&archive_path).expect("create tar archive");
        let encoder = GzEncoder::new(file, Compression::default());
        let mut archive = tar::Builder::new(encoder);
        let payload = b"portable tar uv";
        let mut header = tar::Header::new_gnu();
        header.set_path("uv-x86_64-unknown-linux-gnu/uv").unwrap();
        header.set_size(payload.len() as u64);
        header.set_mode(0o755);
        header.set_cksum();
        archive
            .append(&header, &payload[..])
            .expect("append uv member");
        let encoder = archive.into_inner().expect("finish tar archive");
        encoder.finish().expect("finish gzip archive");

        let release = release_for_target("x86_64-unknown-linux-gnu").expect("read Linux release");
        let extracted =
            extract_uv(&release, &archive_path, directory.path()).expect("extract tar uv");
        assert_eq!(fs::read(extracted.path()).unwrap(), payload);
    }

    #[test]
    fn extracts_uv_executable_from_windows_zip() {
        use zip::write::SimpleFileOptions;

        let directory = tempfile::tempdir().expect("create temp directory");
        let archive_path = directory.path().join("uv.zip");
        let file = fs::File::create(&archive_path).expect("create zip archive");
        let mut archive = zip::ZipWriter::new(file);
        archive
            .start_file(
                "uv.exe",
                SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated),
            )
            .expect("start uv member");
        archive.write_all(b"portable windows uv").unwrap();
        archive.finish().expect("finish zip archive");

        let release = release_for_target("x86_64-pc-windows-msvc").expect("read Windows release");
        let extracted =
            extract_uv(&release, &archive_path, directory.path()).expect("extract zip uv");
        assert_eq!(fs::read(extracted.path()).unwrap(), b"portable windows uv");
    }

    #[test]
    fn progress_line_includes_bar_rate_elapsed_and_eta() {
        let line = format_progress_line(
            "uv 0.13.7 (aarch64-apple-darwin)",
            5 * 1024 * 1024,
            Some(10 * 1024 * 1024),
            Duration::from_secs(2),
        );
        assert!(line.contains("[===============>..............]"));
        assert!(line.contains(" 50%"));
        assert!(line.contains("2.5 MiB/s"));
        assert!(line.contains("elapsed 00:02"));
        assert!(line.contains("ETA 00:02"));
    }

    #[test]
    fn hashes_files_without_loading_them_whole() {
        let directory = tempfile::tempdir().expect("create temp directory");
        let path = directory.path().join("payload");
        fs::write(&path, b"toolframe\n").expect("write payload");
        assert_eq!(
            sha256_file(&path).expect("hash payload"),
            "1b7f64127ed303e96233451d3be76798898167ee182fe1a435c64ec01aac780f"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn accepts_only_the_exact_version_and_target_for_a_pinned_release() {
        let directory = tempfile::tempdir().expect("create temp directory");
        let path = directory.path().join("exact-uv");
        fake_uv(&path, "uv 0.13.7 (test 2026-09-03 aarch64-apple-darwin)");
        let mut release = release_for_target("aarch64-apple-darwin").expect("read release");
        release.executable_sha256 = sha256_file(&path).expect("hash exact fake uv");
        let resolved = inspect_candidate(&path, Some(&release), UvSource::Managed, None)
            .await
            .expect("accept exact fake uv");
        assert_eq!(resolved.version, "0.13.7");

        // Keep each executable fixture immutable after it has been launched.
        let path = directory.path().join("old-uv");
        fake_uv(&path, "uv 0.13.6 (test 2026-09-03 aarch64-apple-darwin)");
        release.executable_sha256 = sha256_file(&path).expect("hash old fake uv");
        let error = inspect_candidate(&path, Some(&release), UvSource::Managed, None)
            .await
            .unwrap_err();
        assert!(
            error.to_string().contains("does not match pinned UV"),
            "{error:#}"
        );

        let path = directory.path().join("wrong-target-uv");
        fake_uv(&path, "uv 0.13.7 (test 2026-09-03 x86_64-apple-darwin)");
        release.executable_sha256 = sha256_file(&path).expect("hash wrong-target fake uv");
        let error = inspect_candidate(&path, Some(&release), UvSource::Managed, None)
            .await
            .unwrap_err();
        assert!(
            error.to_string().contains("expected aarch64-apple-darwin"),
            "{error:#}"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn offline_mode_does_not_download_a_missing_managed_uv() {
        let directory = tempfile::tempdir().expect("create temp directory");
        let release = release_for_target("aarch64-apple-darwin").unwrap();
        let error = resolve_with_path(None, directory.path(), true, None, Some(&release), None)
            .await
            .expect_err("offline resolution should fail")
            .to_string();
        assert!(error.contains("--offline prevents downloading"));
        assert!(!directory.path().join("uv").exists());
    }
}
