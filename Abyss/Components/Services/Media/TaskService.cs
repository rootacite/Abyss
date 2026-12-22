using System.Collections.Concurrent;
using System.Diagnostics;
using System.Formats.Tar;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using System.Threading.Channels;
using Abyss.Components.Services.Misc;
using Abyss.Components.Services.Security;
using Abyss.Components.Static;
using Abyss.Model.Media;
using Microsoft.Extensions.Hosting;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using SQLite;
using TaskStatus = Abyss.Model.Media.TaskStatus;

namespace Abyss.Components.Services.Media;

public class TaskServiceException(int statusCode, string message) : Exception(message)
{
    public int StatusCode { get; } = statusCode;
}

public class TaskService : IHostedService, IDisposable
{
    public const long MaxChunkSize = 20L * 1024 * 1024;
    public const long MaxTaskSize = 32L * 1024 * 1024 * 1024;
    public const long ReserveFreeSpace = 10L * 1024 * 1024 * 1024;
    public const int MaxComicEntries = 100000;
    public static readonly TimeSpan TaskTtl = TimeSpan.FromDays(7);

    public static readonly string[] VideoExtensions = [".mp4", ".mkv", ".webm", ".mov", ".ogg", ".ts", ".m2ts"];
    public static readonly string[] ImageExtensions = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff"];

    private readonly ILogger<TaskService> _logger;
    private readonly ConfigureService _config;
    private readonly ResourceDatabaseService _db;
    private readonly UserService _user;
    private readonly SQLiteAsyncConnection _conn;

    private readonly SemaphoreSlim _dbWriteLock = new(1, 1);
    private readonly SemaphoreSlim _commitLock = new(1, 1);
    private readonly ConcurrentDictionary<long, SemaphoreSlim> _taskLocks = new();
    private readonly Channel<long> _finalizeQueue = Channel.CreateUnbounded<long>();
    private readonly ConcurrentDictionary<long, byte> _queuedFinalize = new();

    private CancellationTokenSource? _cts;
    private Task? _workerTask;

    public readonly string TaskFolder;
    public readonly string VideoFolder;
    public readonly string ImageFolder;
    public readonly string AchieveFolder;

    public TaskService(
        ILogger<TaskService> logger,
        ConfigureService config,
        ResourceDatabaseService db,
        UserService user)
    {
        _logger = logger;
        _config = config;
        _db = db;
        _user = user;

        TaskFolder = Path.Combine(config.MediaRoot, "Tasks");
        VideoFolder = Path.Combine(config.MediaRoot, "Videos");
        ImageFolder = Path.Combine(config.MediaRoot, "Images");
        AchieveFolder = Path.Combine(ImageFolder, ".achieve");

        if (string.IsNullOrWhiteSpace(config.TaskDatabase))
            throw new ArgumentException("Task database path is not configured", nameof(config));

        _conn = new SQLiteAsyncConnection(config.TaskDatabase, SQLiteOpenFlags.ReadWrite | SQLiteOpenFlags.Create);
        _conn.CreateTableAsync<TaskRecord>().Wait();
        _conn.CreateTableAsync<TaskFileRecord>().Wait();
        _conn.CreateTableAsync<TaskChipRecord>().Wait();
        try
        {
            _conn.ExecuteScalarAsync<string>("PRAGMA journal_mode=WAL").Wait();
            _conn.ExecuteScalarAsync<int>("PRAGMA busy_timeout=5000").Wait();
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "Failed to configure SQLite pragmas for task database");
        }
    }

    public Task StartAsync(CancellationToken cancellationToken)
    {
        _cts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        _workerTask = Task.Run(() => WorkerLoopAsync(_cts.Token), CancellationToken.None);

        try
        {
            var recovering = _conn.QueryAsync<TaskRecord>(
                "SELECT * FROM Tasks WHERE Status = ?", (int)TaskStatus.Finalizing).GetAwaiter().GetResult();
            foreach (var t in recovering)
                EnqueueFinalize(t.Id);
        }
        catch (Exception ex)
        {
            _logger.LogError(ex, "Failed to recover finalizing tasks");
        }

        return Task.CompletedTask;
    }

    public async Task StopAsync(CancellationToken cancellationToken)
    {
        try
        {
            _cts?.Cancel();
        }
        catch (ObjectDisposedException)
        {
        }

        if (_workerTask != null)
        {
            try
            {
                await Task.WhenAny(_workerTask, Task.Delay(Timeout.Infinite, cancellationToken));
            }
            catch (OperationCanceledException)
            {
            }
        }
    }

    public void Dispose()
    {
        try
        {
            _cts?.Cancel();
        }
        catch (ObjectDisposedException)
        {
        }
        _cts?.Dispose();
        _dbWriteLock.Dispose();
        _commitLock.Dispose();
        foreach (var l in _taskLocks.Values) l.Dispose();
        _taskLocks.Clear();
    }

    private void EnqueueFinalize(long id)
    {
        if (_queuedFinalize.TryAdd(id, 0))
            _finalizeQueue.Writer.TryWrite(id);
    }

    private async Task WorkerLoopAsync(CancellationToken ct)
    {
        try
        {
            await foreach (var id in _finalizeQueue.Reader.ReadAllAsync(ct))
            {
                _queuedFinalize.TryRemove(id, out _);
                try
                {
                    await FinalizeTaskAsync(id, ct);
                }
                catch (OperationCanceledException) when (ct.IsCancellationRequested)
                {
                    break;
                }
                catch (Exception ex)
                {
                    _logger.LogError(ex, "Unhandled error while finalizing task {TaskId}", id);
                    await MarkFailedAsync(id, ex.Message);
                }
            }
        }
        catch (OperationCanceledException)
        {
        }
    }

    private static long Now() => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();

    private static string TruncateError(string? message)
    {
        if (string.IsNullOrWhiteSpace(message)) return "Unknown error";
        return message.Length <= 1000 ? message : message[..1000];
    }

    private SemaphoreSlim GetTaskLock(long taskId) => _taskLocks.GetOrAdd(taskId, _ => new SemaphoreSlim(1, 1));

    private string GetTaskDir(long taskId) => Path.Combine(TaskFolder, taskId.ToString());

    private string GetPayloadDir(long taskId) => Path.Combine(GetTaskDir(taskId), "payload");

    private string GetStagingFilePath(TaskRecord task, string logicalPath)
    {
        var taskDir = GetTaskDir(task.Id);
        if (task.Type == TaskType.Image)
        {
            return Path.Combine(taskDir, "upload", logicalPath);
        }

        var payloadRoot = Path.Combine(taskDir, "payload");
        var result = Helpers.SafePathCombine(payloadRoot, logicalPath);
        if (result == null)
            throw new TaskServiceException(400, "Invalid file path");
        return result;
    }

    public static List<ChipDesc> SliceFile(long fileSize)
    {
        var chips = new List<ChipDesc>();
        if (fileSize <= 0) return chips;

        long remaining = fileSize;
        long addr = 0;
        uint id = 0;
        while (remaining > 0)
        {
            long chunk = Math.Min(remaining, MaxChunkSize);
            chips.Add(new ChipDesc { Id = id++, Addr = addr, Size = chunk });
            addr += chunk;
            remaining -= chunk;
        }

        return chips;
    }

    public static bool IsFileNameSafe(string? fileName)
    {
        if (string.IsNullOrWhiteSpace(fileName))
            return false;

        if (fileName.Contains(Path.DirectorySeparatorChar) ||
            fileName.Contains(Path.AltDirectorySeparatorChar) ||
            fileName.Contains('\\') ||
            fileName.Contains('/'))
            return false;

        char[] invalidChars = Path.GetInvalidFileNameChars();
        if (fileName.Any(c => invalidChars.Contains(c)))
            return false;

        string[] reservedNames = {
            "CON", "PRN", "AUX", "NUL",
            "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
            "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"
        };
        string nameWithoutExtension = Path.GetFileNameWithoutExtension(fileName).ToUpperInvariant();
        if (reservedNames.Contains(nameWithoutExtension))
            return false;

        return true;
    }

    public static bool IsSafeRelativePath(string? path, bool allowSubdirectory, out string normalized)
    {
        normalized = "";
        if (string.IsNullOrWhiteSpace(path)) return false;
        if (path.Length > 512) return false;
        if (path.Contains('\\') || path.Contains('\0') || path.Contains(':')) return false;
        if (path.StartsWith('/') || path.EndsWith('/')) return false;

        var parts = path.Split('/');
        if (!allowSubdirectory && parts.Length != 1) return false;
        foreach (var part in parts)
        {
            if (string.IsNullOrEmpty(part) || part == "." || part == "..") return false;
            if (part.StartsWith('.')) return false;
            if (!IsFileNameSafe(part)) return false;
        }

        normalized = string.Join('/', parts);
        return true;
    }

    public static bool IsSha256Hex(string? value)
    {
        if (string.IsNullOrEmpty(value) || value.Length != 64) return false;
        foreach (var c in value)
        {
            if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')))
                return false;
        }
        return true;
    }

    public static string NormalizeSha256(string? value)
    {
        if (string.IsNullOrWhiteSpace(value)) return "";
        var v = value.Trim().ToLowerInvariant();
        if (!IsSha256Hex(v))
            throw new TaskServiceException(400, "Invalid sha256 value");
        return v;
    }

    private static void ValidateFileSpec(TaskFileSpec file)
    {
        if (file.Size < 0 || file.Size > MaxTaskSize)
            throw new TaskServiceException(413, "File size exceeds the allowed limit");
        NormalizeSha256(file.Sha256);
    }

    public static List<(TaskFileSpec Spec, string Path)> ValidateCreationFiles(TaskType type, List<TaskFileSpec>? files)
    {
        if (files == null || files.Count == 0)
            throw new TaskServiceException(400, "No files specified");

        var result = new List<(TaskFileSpec, string)>();
        var seen = new HashSet<string>(StringComparer.Ordinal);

        if (type == TaskType.Image)
        {
            if (files.Count != 1)
                throw new TaskServiceException(400, "Comic task must contain exactly comic.tar.xz");
            var f = files[0];
            if (!IsSafeRelativePath(f.Path, false, out var norm) || norm != "comic.tar.xz")
                throw new TaskServiceException(400, "Comic task file must be comic.tar.xz");
            ValidateFileSpec(f);
            if (f.Size <= 0)
                throw new TaskServiceException(400, "comic.tar.xz must not be empty");
            return [(f, norm)];
        }

        if (type != TaskType.Video)
            throw new TaskServiceException(400, "Unsupported task type");

        bool hasVideo = false, hasSummary = false, hasCover = false;
        foreach (var f in files)
        {
            if (!IsSafeRelativePath(f.Path, true, out var norm))
                throw new TaskServiceException(400, $"Invalid file path: {f.Path}");
            ValidateFileSpec(f);

            string finalPath;
            if (!norm.Contains('/'))
            {
                if (norm == "summary.json")
                {
                    if (hasSummary) throw new TaskServiceException(400, "Duplicate summary.json");
                    if (f.Size <= 0) throw new TaskServiceException(400, "summary.json must not be empty");
                    hasSummary = true;
                    finalPath = norm;
                }
                else if (norm == "cover.jpg")
                {
                    if (hasCover) throw new TaskServiceException(400, "Duplicate cover.jpg");
                    if (f.Size <= 0) throw new TaskServiceException(400, "cover.jpg must not be empty");
                    hasCover = true;
                    finalPath = norm;
                }
                else if (norm.StartsWith("video.", StringComparison.OrdinalIgnoreCase))
                {
                    var ext = Path.GetExtension(norm).ToLowerInvariant();
                    if (!VideoExtensions.Contains(ext) ||
                        !string.Equals(norm, "video" + ext, StringComparison.OrdinalIgnoreCase))
                        throw new TaskServiceException(400, $"Unsupported video file: {norm}");
                    if (hasVideo) throw new TaskServiceException(400, "Duplicate video file");
                    if (f.Size <= 0) throw new TaskServiceException(400, "Video file must not be empty");
                    hasVideo = true;
                    finalPath = "video" + ext;
                }
                else if (norm.EndsWith(".vtt", StringComparison.OrdinalIgnoreCase) ||
                         norm.EndsWith(".ass", StringComparison.OrdinalIgnoreCase))
                {
                    finalPath = norm;
                }
                else
                {
                    throw new TaskServiceException(400, $"Unsupported video task file: {norm}");
                }
            }
            else
            {
                var parts = norm.Split('/');
                if (parts.Length != 2 || parts[0] != "gallery")
                    throw new TaskServiceException(400, $"Unsupported video task file: {norm}");
                var ext = Path.GetExtension(parts[1]).ToLowerInvariant();
                if (!ImageExtensions.Contains(ext))
                    throw new TaskServiceException(400, $"Unsupported gallery image: {norm}");
                if (f.Size <= 0)
                    throw new TaskServiceException(400, "Gallery image must not be empty");
                finalPath = norm;
            }

            if (!seen.Add(finalPath))
                throw new TaskServiceException(400, $"Duplicate file path: {finalPath}");

            result.Add((f, finalPath));
        }

        if (!hasVideo) throw new TaskServiceException(400, "Video task requires a video.<ext> file");
        if (!hasSummary) throw new TaskServiceException(400, "Video task requires summary.json");
        if (!hasCover) throw new TaskServiceException(400, "Video task requires cover.jpg");
        return result;
    }

    public static void CreateEmptyFile(string filePath, long sizeInBytes)
    {
        if (sizeInBytes < 0) throw new ArgumentOutOfRangeException(nameof(sizeInBytes));
        using var fs = new FileStream(filePath, FileMode.Create, FileAccess.Write, FileShare.ReadWrite);
        fs.SetLength(sizeInBytes);
    }

    public static long GetAvailableFreeSpace(string directoryPath)
    {
        try
        {
            if (string.IsNullOrWhiteSpace(directoryPath))
                return -1;

            var full = Path.GetFullPath(directoryPath);
            var probe = full;
            while (!string.IsNullOrEmpty(probe) && !Directory.Exists(probe))
            {
                var parent = Path.GetDirectoryName(probe);
                if (parent == null || parent == probe) break;
                probe = parent;
            }

            string bestRoot = "";
            long bestFree = -1;
            foreach (var drive in DriveInfo.GetDrives())
            {
                try
                {
                    if (!drive.IsReady) continue;
                    var root = Path.GetFullPath(drive.RootDirectory.FullName);
                    var prefix = root.EndsWith(Path.DirectorySeparatorChar) ? root : root + Path.DirectorySeparatorChar;
                    if ((probe == root || probe.StartsWith(prefix, StringComparison.Ordinal)) &&
                        root.Length > bestRoot.Length)
                    {
                        bestRoot = root;
                        bestFree = drive.AvailableFreeSpace;
                    }
                }
                catch
                {
                    // ignore unavailable drive
                }
            }

            if (bestFree >= 0) return bestFree;

            var fallbackRoot = Path.GetPathRoot(probe);
            if (string.IsNullOrEmpty(fallbackRoot)) return -1;
            var fallback = new DriveInfo(fallbackRoot);
            return fallback.IsReady ? fallback.AvailableFreeSpace : -1;
        }
        catch
        {
            return -1;
        }
    }

    private static void ValidateCreationMetadata(TaskCreation creation, out string permission)
    {
        var type = creation.Type;
        if (type is not (TaskType.Video or TaskType.Image))
            throw new TaskServiceException(400, "Unsupported task type");

        if (!string.IsNullOrEmpty(creation.Klass) &&
            (creation.Klass.Length > 16 || !IsFileNameSafe(creation.Klass)))
            throw new TaskServiceException(400, "Invalid klass");

        if (type == TaskType.Video && string.IsNullOrWhiteSpace(creation.Klass))
            throw new TaskServiceException(400, "Video task requires klass");

        if (creation.Name.Length > 64)
            throw new TaskServiceException(400, "Name is too long");
        if (type == TaskType.Video && string.IsNullOrWhiteSpace(creation.Name))
            throw new TaskServiceException(400, "Video task requires name");
        if (creation.Author.Length > 32)
            throw new TaskServiceException(400, "Author is too long");
        if (creation.Group.Length > 64)
            throw new TaskServiceException(400, "Group is too long");

        permission = string.IsNullOrWhiteSpace(creation.Permission) ? "rw,--,--" : creation.Permission.Trim();
        if (!ResourceDatabaseService.PermissionRegex.IsMatch(permission))
            throw new TaskServiceException(400, "Invalid permission format");
    }

    private static string ComputeSha256(ReadOnlySpan<byte> data)
    {
        Span<byte> hash = stackalloc byte[32];
        SHA256.HashData(data, hash);
        return Convert.ToHexString(hash).ToLowerInvariant();
    }

    private static async Task ReadExactlyAsync(Stream stream, byte[] buffer, CancellationToken ct)
    {
        int read = 0;
        while (read < buffer.Length)
        {
            int n = await stream.ReadAsync(buffer.AsMemory(read, buffer.Length - read), ct);
            if (n == 0)
                throw new TaskServiceException(400, "Unexpected end of chunk stream");
            read += n;
        }
    }

    private void CheckTaskAccess(long uid, TaskRecord task)
    {
        if (uid == -1)
            throw new TaskServiceException(403, "Access Denied");
        if (uid != 1 && uid != task.Owner)
            throw new TaskServiceException(403, "Access Denied");
    }

    private async Task<TaskRecord?> FindTaskAsync(long id) => await _conn.FindAsync<TaskRecord>(id);

    private async Task UpdateTaskRecordAsync(TaskRecord task)
    {
        await _dbWriteLock.WaitAsync();
        try
        {
            await _conn.UpdateAsync(task);
        }
        finally
        {
            _dbWriteLock.Release();
        }
    }

    private async Task<List<TaskFileRecord>> GetTaskFilesAsync(long taskId)
    {
        return await _conn.Table<TaskFileRecord>().Where(f => f.TaskId == taskId).ToListAsync();
    }

    private async Task<List<TaskChipRecord>> GetTaskChipsAsync(long taskId)
    {
        return await _conn.Table<TaskChipRecord>().Where(c => c.TaskId == taskId).ToListAsync();
    }

    private TaskSummary ToSummary(TaskRecord task, List<TaskChipRecord> chips)
    {
        return new TaskSummary
        {
            Id = task.Id,
            Type = task.Type,
            Status = task.Status,
            Klass = task.Class,
            Name = task.Name,
            TotalSize = task.TotalSize,
            UploadedSize = chips.Where(c => c.State == ChipState.Verified).Sum(c => c.Size),
            TargetId = task.TargetId,
            Error = task.ErrorMessage,
            CreatedAt = task.CreatedAt,
            UpdatedAt = task.UpdatedAt
        };
    }

    private TaskDetailResponse ToDetail(TaskRecord task, List<TaskFileRecord> files, List<TaskChipRecord> chips)
    {
        var detail = new TaskDetailResponse
        {
            Id = task.Id,
            Type = task.Type,
            Status = task.Status,
            Klass = task.Class,
            Name = task.Name,
            TotalSize = task.TotalSize,
            UploadedSize = chips.Where(c => c.State == ChipState.Verified).Sum(c => c.Size),
            TargetId = task.TargetId,
            Error = task.ErrorMessage,
            CreatedAt = task.CreatedAt,
            UpdatedAt = task.UpdatedAt,
            ChunkSize = MaxChunkSize
        };

        foreach (var file in files.OrderBy(f => f.Id))
        {
            detail.Files.Add(new TaskFileDesc
            {
                FileId = file.Id,
                Path = file.Path,
                Size = file.Size,
                Sha256 = file.Sha256,
                VerifiedChipIds = chips
                    .Where(c => c.FileId == file.Id && c.State == ChipState.Verified)
                    .Select(c => c.ChipId)
                    .OrderBy(x => x)
                    .ToList()
            });
        }

        return detail;
    }

    public async Task CleanupExpiredAsync()
    {
        List<TaskRecord> expired;
        try
        {
            expired = await _conn.QueryAsync<TaskRecord>(
                "SELECT * FROM Tasks WHERE Status IN (?, ?) AND ExpiresAt < ?",
                (int)TaskStatus.Created, (int)TaskStatus.Uploading, Now());
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "Failed to query expired tasks");
            return;
        }

        foreach (var t in expired)
        {
            var taskLock = GetTaskLock(t.Id);
            await taskLock.WaitAsync();
            try
            {
                var latest = await FindTaskAsync(t.Id);
                if (latest == null) continue;
                if (latest.Status != TaskStatus.Created && latest.Status != TaskStatus.Uploading) continue;
                if (latest.ExpiresAt >= Now()) continue;
                latest.Status = TaskStatus.Expired;
                latest.UpdatedAt = Now();
                await UpdateTaskRecordAsync(latest);
                DeleteTaskDirectorySafe(latest.Id);
            }
            catch (Exception ex)
            {
                _logger.LogWarning(ex, "Failed to expire task {TaskId}", t.Id);
            }
            finally
            {
                taskLock.Release();
            }
        }
    }

    public async Task<TaskCreationResponse> CreateAsync(string token, string ip, TaskCreation creation)
    {
        var uid = _user.Validate(token, ip);
        if (uid == -1)
            throw new TaskServiceException(403, "Access Denied");

        try
        {
            await CleanupExpiredAsync();
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "Expired task cleanup failed during create");
        }

        ValidateCreationMetadata(creation, out var permission);
        var validatedFiles = ValidateCreationFiles(creation.Type, creation.Files);
        long totalSize = validatedFiles.Sum(x => x.Spec.Size);
        if (totalSize <= 0 || totalSize > MaxTaskSize)
            throw new TaskServiceException(413, "Task size exceeds the allowed limit");

        await _dbWriteLock.WaitAsync();
        try
        {
            var active = await _conn.QueryAsync<TaskRecord>(
                "SELECT * FROM Tasks WHERE Status IN (?, ?, ?)",
                (int)TaskStatus.Created, (int)TaskStatus.Uploading, (int)TaskStatus.Finalizing);
            long reserved = active.Sum(t => t.TotalSize);
            long free = GetAvailableFreeSpace(_config.MediaRoot);
            if (free >= 0 && free - reserved - totalSize < ReserveFreeSpace)
                throw new TaskServiceException(507, "Insufficient storage");
        }
        finally
        {
            _dbWriteLock.Release();
        }

        long now = Now();
        var task = new TaskRecord
        {
            Owner = uid,
            Type = creation.Type,
            Status = TaskStatus.Created,
            Class = creation.Type == TaskType.Video ? creation.Klass : "",
            Name = creation.Name ?? "",
            Author = creation.Author ?? "",
            GroupName = creation.Group ?? "",
            Permission = permission,
            TotalSize = totalSize,
            CreatedAt = now,
            UpdatedAt = now,
            ExpiresAt = now + (long)TaskTtl.TotalMilliseconds
        };

        await _dbWriteLock.WaitAsync();
        try
        {
            await _conn.InsertAsync(task);
        }
        finally
        {
            _dbWriteLock.Release();
        }

        var response = new TaskCreationResponse
        {
            Id = task.Id,
            Type = task.Type,
            Status = task.Status,
            ChunkSize = MaxChunkSize
        };

        try
        {
            Directory.CreateDirectory(GetTaskDir(task.Id));
            foreach (var (spec, normalizedPath) in validatedFiles)
            {
                var sha = NormalizeSha256(spec.Sha256);
                var fileRecord = new TaskFileRecord
                {
                    TaskId = task.Id,
                    Path = normalizedPath,
                    Size = spec.Size,
                    Sha256 = sha,
                    IsArchive = creation.Type == TaskType.Image
                };

                await _dbWriteLock.WaitAsync();
                try
                {
                    await _conn.InsertAsync(fileRecord);
                }
                finally
                {
                    _dbWriteLock.Release();
                }

                string stagingPath = GetStagingFilePath(task, normalizedPath);
                var parent = Path.GetDirectoryName(stagingPath);
                if (!string.IsNullOrEmpty(parent))
                    Directory.CreateDirectory(parent);
                CreateEmptyFile(stagingPath, spec.Size);

                var chipDesc = SliceFile(spec.Size);
                if (chipDesc.Count > 0)
                {
                    var chipRecords = chipDesc.Select(c => new TaskChipRecord
                    {
                        TaskId = task.Id,
                        FileId = fileRecord.Id,
                        ChipId = c.Id,
                        Addr = c.Addr,
                        Size = c.Size,
                        State = ChipState.Created,
                        UpdatedAt = now
                    }).ToList();

                    await _dbWriteLock.WaitAsync();
                    try
                    {
                        await _conn.InsertAllAsync(chipRecords);
                    }
                    finally
                    {
                        _dbWriteLock.Release();
                    }
                }

                response.Files.Add(new TaskFileDesc
                {
                    FileId = fileRecord.Id,
                    Path = normalizedPath,
                    Size = spec.Size,
                    Sha256 = sha
                });
            }

            return response;
        }
        catch (Exception ex)
        {
            _logger.LogError(ex, "Failed to initialize task {TaskId}", task.Id);
            await MarkFailedAsync(task.Id, ex.Message);
            throw;
        }
    }

    public async Task<List<TaskSummary>> QueryAsync(string token, string ip)
    {
        var uid = _user.Validate(token, ip);
        if (uid == -1)
            return new List<TaskSummary>();

        List<TaskRecord> tasks;
        if (uid == 1)
            tasks = await _conn.Table<TaskRecord>().ToListAsync();
        else
            tasks = await _conn.Table<TaskRecord>().Where(t => t.Owner == uid).ToListAsync();

        var result = new List<TaskSummary>(tasks.Count);
        foreach (var task in tasks.OrderByDescending(t => t.UpdatedAt))
        {
            var chips = await GetTaskChipsAsync(task.Id);
            result.Add(ToSummary(task, chips));
        }

        return result;
    }

    public async Task<TaskDetailResponse> GetTaskAsync(long id, string token, string ip)
    {
        var uid = _user.Validate(token, ip);
        var task = await FindTaskAsync(id) ?? throw new TaskServiceException(404, "Task not found");
        CheckTaskAccess(uid, task);
        var files = await GetTaskFilesAsync(id);
        var chips = await GetTaskChipsAsync(id);
        return ToDetail(task, files, chips);
    }

    public async Task<TaskChunkResponse> UploadChunkAsync(
        long taskId,
        long fileId,
        uint chipId,
        Stream body,
        long? contentLength,
        string? chunkSha256,
        string token,
        string ip,
        CancellationToken ct = default)
    {
        var uid = _user.Validate(token, ip);
        var task = await FindTaskAsync(taskId) ?? throw new TaskServiceException(404, "Task not found");
        CheckTaskAccess(uid, task);
        if (task.Status != TaskStatus.Created && task.Status != TaskStatus.Uploading)
            throw new TaskServiceException(409, $"Task is not uploadable (status: {task.Status})");

        var file = await _conn.FindAsync<TaskFileRecord>(fileId)
            ?? throw new TaskServiceException(404, "Task file not found");
        if (file.TaskId != taskId)
            throw new TaskServiceException(404, "Task file not found");

        var chip = await _conn.Table<TaskChipRecord>()
            .Where(c => c.TaskId == taskId && c.FileId == fileId && c.ChipId == chipId)
            .FirstOrDefaultAsync()
            ?? throw new TaskServiceException(404, "Chunk not found");

        if (contentLength == null || contentLength.Value != chip.Size)
            throw new TaskServiceException(400, "Content-Length does not match chunk size");
        if (chip.Size < 0 || chip.Size > MaxChunkSize)
            throw new TaskServiceException(400, "Invalid chunk size");

        var expectedHash = (chunkSha256 ?? "").Trim().ToLowerInvariant();
        if (!IsSha256Hex(expectedHash))
            throw new TaskServiceException(400, "Missing or invalid X-Chunk-Sha256 header");

        var buffer = new byte[(int)chip.Size];
        await ReadExactlyAsync(body, buffer, ct);

        var actualHash = ComputeSha256(buffer);
        if (!string.Equals(actualHash, expectedHash, StringComparison.Ordinal))
            throw new TaskServiceException(400, "Chunk hash mismatch");

        var taskLock = GetTaskLock(taskId);
        await taskLock.WaitAsync(ct);
        try
        {
            task = await FindTaskAsync(taskId) ?? throw new TaskServiceException(404, "Task not found");
            CheckTaskAccess(uid, task);
            if (task.Status is not (TaskStatus.Created or TaskStatus.Uploading))
                throw new TaskServiceException(409, $"Task is not uploadable (status: {task.Status})");

            chip = await _conn.Table<TaskChipRecord>()
                .Where(c => c.TaskId == taskId && c.FileId == fileId && c.ChipId == chipId)
                .FirstOrDefaultAsync()
                ?? throw new TaskServiceException(404, "Chunk not found");

            if (chip.State == ChipState.Verified)
            {
                if (string.Equals(chip.Sha256, actualHash, StringComparison.OrdinalIgnoreCase))
                    return new TaskChunkResponse
                    {
                        FileId = fileId,
                        ChipId = chipId,
                        Sha256 = actualHash,
                        State = ChipState.Verified
                    };
                throw new TaskServiceException(409, "Chunk already verified with a different hash");
            }

            var stagingPath = GetStagingFilePath(task, file.Path);
            if (!File.Exists(stagingPath))
                throw new TaskServiceException(409, "Staging file is missing");

            using (var fs = new FileStream(stagingPath, FileMode.Open, FileAccess.Write, FileShare.ReadWrite))
            {
                RandomAccess.Write(fs.SafeFileHandle, buffer, chip.Addr);
                fs.Flush(true);
            }

            long now = Now();
            chip.Sha256 = actualHash;
            chip.State = ChipState.Verified;
            chip.UpdatedAt = now;

            await _dbWriteLock.WaitAsync(ct);
            try
            {
                await _conn.UpdateAsync(chip);
                if (task.Status == TaskStatus.Created)
                {
                    task.Status = TaskStatus.Uploading;
                    task.UpdatedAt = now;
                    await _conn.UpdateAsync(task);
                }
                else
                {
                    task.UpdatedAt = now;
                    await _conn.UpdateAsync(task);
                }
            }
            finally
            {
                _dbWriteLock.Release();
            }

            return new TaskChunkResponse
            {
                FileId = fileId,
                ChipId = chipId,
                Sha256 = actualHash,
                State = ChipState.Verified
            };
        }
        finally
        {
            taskLock.Release();
        }
    }

    public async Task<TaskCompleteResponse> CompleteAsync(long id, string token, string ip)
    {
        var uid = _user.Validate(token, ip);
        var task = await FindTaskAsync(id) ?? throw new TaskServiceException(404, "Task not found");
        CheckTaskAccess(uid, task);

        var taskLock = GetTaskLock(id);
        await taskLock.WaitAsync();
        try
        {
            task = await FindTaskAsync(id) ?? throw new TaskServiceException(404, "Task not found");
            CheckTaskAccess(uid, task);

            if (task.Status == TaskStatus.Finalizing)
                return new TaskCompleteResponse { Id = id, Status = TaskStatus.Finalizing };
            if (task.Status == TaskStatus.Completed)
                throw new TaskServiceException(409, "Task is already completed");
            if (task.Status is not (TaskStatus.Created or TaskStatus.Uploading))
                throw new TaskServiceException(409, $"Task cannot be completed (status: {task.Status})");

            var files = await GetTaskFilesAsync(id);
            var chips = await GetTaskChipsAsync(id);
            foreach (var file in files)
            {
                var expectedChips = SliceFile(file.Size);
                var fileChips = chips.Where(c => c.FileId == file.Id).ToList();
                if (fileChips.Count != expectedChips.Count ||
                    fileChips.Any(c => c.State != ChipState.Verified))
                    throw new TaskServiceException(409, $"Unfinished chunks for file {file.Path}");

                var stagingPath = GetStagingFilePath(task, file.Path);
                if (!File.Exists(stagingPath) || new FileInfo(stagingPath).Length != file.Size)
                    throw new TaskServiceException(409, $"Staging file mismatch for {file.Path}");
            }

            task.Status = TaskStatus.Finalizing;
            task.UpdatedAt = Now();
            await UpdateTaskRecordAsync(task);
        }
        finally
        {
            taskLock.Release();
        }

        EnqueueFinalize(id);
        return new TaskCompleteResponse { Id = id, Status = TaskStatus.Finalizing };
    }

    public async Task CancelAsync(long id, string token, string ip)
    {
        var uid = _user.Validate(token, ip);
        var task = await FindTaskAsync(id) ?? throw new TaskServiceException(404, "Task not found");
        CheckTaskAccess(uid, task);

        var taskLock = GetTaskLock(id);
        await taskLock.WaitAsync();
        try
        {
            task = await FindTaskAsync(id) ?? throw new TaskServiceException(404, "Task not found");
            CheckTaskAccess(uid, task);

            if (task.Status is TaskStatus.Completed or TaskStatus.Failed or TaskStatus.Canceled or TaskStatus.Expired)
                throw new TaskServiceException(409, $"Task cannot be canceled (status: {task.Status})");
            if (task.Status == TaskStatus.Finalizing)
                throw new TaskServiceException(409, "Task is finalizing and cannot be canceled");

            task.Status = TaskStatus.Canceled;
            task.UpdatedAt = Now();
            await UpdateTaskRecordAsync(task);
            DeleteTaskDirectorySafe(id);
        }
        finally
        {
            taskLock.Release();
        }
    }

    private async Task MarkFailedAsync(long id, string? message)
    {
        try
        {
            var task = await FindTaskAsync(id);
            if (task == null) return;
            if (task.Status is TaskStatus.Completed or TaskStatus.Canceled or TaskStatus.Expired) return;
            task.Status = TaskStatus.Failed;
            task.ErrorMessage = TruncateError(message);
            task.UpdatedAt = Now();
            await UpdateTaskRecordAsync(task);
            DeleteTaskDirectorySafe(id);
        }
        catch (Exception ex)
        {
            _logger.LogError(ex, "Failed to mark task {TaskId} as failed", id);
        }
    }

    private void DeleteTaskDirectorySafe(long taskId)
    {
        try
        {
            var dir = GetTaskDir(taskId);
            var fullTaskRoot = Path.GetFullPath(TaskFolder);
            var fullDir = Path.GetFullPath(dir);
            if (!fullDir.StartsWith(fullTaskRoot, StringComparison.Ordinal)) return;
            if (Directory.Exists(fullDir))
                Directory.Delete(fullDir, true);
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "Failed to delete task staging directory {TaskId}", taskId);
        }
    }

    private static long AllocateNumericId(string parentDirectory)
    {
        Directory.CreateDirectory(parentDirectory);
        var existing = new HashSet<long>();
        foreach (var dir in Directory.GetDirectories(parentDirectory))
        {
            var name = Path.GetFileName(dir);
            if (long.TryParse(name, out var id) && id > 0)
                existing.Add(id);
        }

        long newId = 1;
        while (existing.Contains(newId))
            newId++;
        return newId;
    }

    private async Task EnsureDirectoryResourceAsync(string directory, int owner, string permission)
    {
        var full = Path.GetFullPath(directory);
        var rel = Path.GetRelativePath(_config.MediaRoot, full);
        var uid = ResourceDatabaseService.Uid(rel);
        if (await _db.GetResourceAttributeByUidAsync(uid) != null) return;
        await _db.InsertResourceAttributeAsync(new ResourceAttribute
        {
            Uid = uid,
            Owner = owner,
            Permission = permission
        });
    }

    private async Task RegisterResourcesAsync(IEnumerable<string> fullPaths, int owner, string permission)
    {
        var mediaRootFull = Path.GetFullPath(_config.MediaRoot);
        var uids = new List<string>();
        foreach (var p in fullPaths)
        {
            var full = Path.GetFullPath(p);
            if (!full.StartsWith(mediaRootFull, StringComparison.Ordinal)) continue;
            var rel = Path.GetRelativePath(_config.MediaRoot, full);
            uids.Add(ResourceDatabaseService.Uid(rel));
        }

        uids = uids.Distinct(StringComparer.OrdinalIgnoreCase).ToList();
        if (uids.Count == 0) return;

        var existing = await _db.GetResourceAttributesByUidsAsync(uids);
        var existingSet = existing.Select(x => x.Uid).ToHashSet(StringComparer.OrdinalIgnoreCase);
        var missing = uids.Where(u => !existingSet.Contains(u))
            .Select(u => new ResourceAttribute
            {
                Uid = u,
                Owner = owner,
                Permission = permission
            })
            .ToList();

        const int batchSize = 300;
        for (int i = 0; i < missing.Count; i += batchSize)
        {
            var batch = missing.Skip(i).Take(batchSize).ToList();
            var result = await _db.InsertResourceAttributesAsync(batch);
            if (result < 0)
                throw new InvalidOperationException("Failed to register resource attributes");
        }
    }

    private async Task RegisterTreeAsync(string rootDirectory, int owner, string permission)
    {
        var paths = new List<string> { Path.GetFullPath(rootDirectory) };
        paths.AddRange(Directory.EnumerateFileSystemEntries(rootDirectory, "*", SearchOption.AllDirectories));
        await RegisterResourcesAsync(paths, owner, permission);
    }

    private async Task CompleteTaskAsync(TaskRecord task, long targetId)
    {
        task.TargetId = targetId;
        task.Status = TaskStatus.Completed;
        task.ErrorMessage = null;
        task.UpdatedAt = Now();
        await UpdateTaskRecordAsync(task);
        DeleteTaskDirectorySafe(task.Id);
    }

    public async Task FinalizeTaskAsync(long id, CancellationToken ct = default)
    {
        var task = await FindTaskAsync(id);
        if (task == null || task.Status != TaskStatus.Finalizing) return;

        try
        {
            switch (task.Type)
            {
                case TaskType.Video:
                    await FinalizeVideoAsync(task, ct);
                    break;
                case TaskType.Image:
                    await FinalizeComicAsync(task, ct);
                    break;
                default:
                    throw new InvalidOperationException($"Unsupported task type: {task.Type}");
            }
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested)
        {
            throw;
        }
        catch (Exception ex)
        {
            _logger.LogError(ex, "Task {TaskId} finalization failed", id);
            await MarkFailedAsync(id, ex.Message);
        }
    }

    private async Task FinalizeVideoAsync(TaskRecord task, CancellationToken ct)
    {
        await _commitLock.WaitAsync(ct);
        try
        {
            var latest = await FindTaskAsync(task.Id);
            if (latest == null || latest.Status != TaskStatus.Finalizing) return;

            var payloadDir = GetPayloadDir(latest.Id);
            var classDir = Helpers.SafePathCombine(VideoFolder, latest.Class)
                ?? throw new TaskServiceException(400, "Invalid class directory");
            var targetDir = latest.TargetId.HasValue
                ? Path.Combine(classDir, latest.TargetId.Value.ToString())
                : "";

            if (latest.TargetId.HasValue && Directory.Exists(targetDir) && !Directory.Exists(payloadDir))
            {
                await EnsureDirectoryResourceAsync(classDir, latest.Owner, "rw,r-,r-");
                await RegisterTreeAsync(targetDir, latest.Owner, latest.Permission);
                await CompleteTaskAsync(latest, latest.TargetId.Value);
                return;
            }

            if (!Directory.Exists(payloadDir))
                throw new InvalidOperationException("Staging payload directory is missing");

            var summaryPath = Path.Combine(payloadDir, "summary.json");
            if (!File.Exists(summaryPath))
                throw new InvalidOperationException("summary.json is missing");
            var summaryText = await File.ReadAllTextAsync(summaryPath, ct);
            var summaryObj = JsonConvert.DeserializeObject<JObject>(summaryText)
                ?? throw new InvalidOperationException("summary.json is invalid");
            if (!string.IsNullOrWhiteSpace(latest.Name)) summaryObj["name"] = latest.Name;
            if (!string.IsNullOrWhiteSpace(latest.Author)) summaryObj["author"] = latest.Author;
            if (!string.IsNullOrWhiteSpace(latest.GroupName)) summaryObj["group"] = latest.GroupName;
            var video = summaryObj.ToObject<Video>()
                ?? throw new InvalidOperationException("summary.json is not a valid video summary");
            if (string.IsNullOrWhiteSpace(video.Name))
                throw new InvalidOperationException("Video summary name is empty");
            await File.WriteAllTextAsync(summaryPath, summaryObj.ToString(Formatting.Indented), ct);

            Directory.CreateDirectory(VideoFolder);
            Directory.CreateDirectory(classDir);

            long targetId;
            if (latest.TargetId.HasValue)
            {
                targetId = latest.TargetId.Value;
                targetDir = Path.Combine(classDir, targetId.ToString());
            }
            else
            {
                targetId = AllocateNumericId(classDir);
                targetDir = Path.Combine(classDir, targetId.ToString());
                latest.TargetId = targetId;
                latest.UpdatedAt = Now();
                await UpdateTaskRecordAsync(latest);
            }

            await EnsureDirectoryResourceAsync(classDir, latest.Owner, "rw,r-,r-");

            if (!Directory.Exists(targetDir))
            {
                Directory.Move(payloadDir, targetDir);
            }
            else if (Directory.Exists(payloadDir))
            {
                throw new InvalidOperationException("Target media directory already exists");
            }

            await RegisterTreeAsync(targetDir, latest.Owner, latest.Permission);
            await CompleteTaskAsync(latest, targetId);
        }
        finally
        {
            _commitLock.Release();
        }
    }

    private async Task<Comic> ValidateComicPayloadAsync(string payloadDir, CancellationToken ct)
    {
        var summaryPath = Path.Combine(payloadDir, "summary.json");
        if (!File.Exists(summaryPath))
            throw new InvalidOperationException("Comic archive does not contain summary.json");

        var text = await File.ReadAllTextAsync(summaryPath, ct);
        var comic = JsonConvert.DeserializeObject<Comic>(text)
            ?? throw new InvalidOperationException("Comic summary.json is invalid");
        if (comic.List == null || comic.List.Count == 0)
            throw new InvalidOperationException("Comic summary.json list is empty");

        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var page in comic.List)
        {
            if (!IsFileNameSafe(page) || !seen.Add(page))
                throw new InvalidOperationException($"Invalid comic page name: {page}");
            if (page == "summary.json")
                throw new InvalidOperationException("Comic list contains summary.json");
            var pagePath = Path.Combine(payloadDir, page);
            if (!File.Exists(pagePath))
                throw new InvalidOperationException($"Comic page listed in summary.json is missing: {page}");
        }

        return comic;
    }

    private static async Task ExtractComicArchiveAsync(string archivePath, string payloadDir, CancellationToken ct)
    {
        Directory.CreateDirectory(payloadDir);

        var psi = new ProcessStartInfo("xz")
        {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true
        };
        psi.ArgumentList.Add("-dc");
        psi.ArgumentList.Add("--");
        psi.ArgumentList.Add(archivePath);

        using var proc = Process.Start(psi)
            ?? throw new InvalidOperationException("Failed to start xz decompressor");
        var stderrTask = proc.StandardError.ReadToEndAsync(ct);
        try
        {
            using var tar = new TarReader(proc.StandardOutput.BaseStream, leaveOpen: false);
            int entryCount = 0;
            long totalUncompressed = 0;
            var seen = new HashSet<string>(StringComparer.Ordinal);

            while (true)
            {
                var entry = await tar.GetNextEntryAsync(copyData: false, ct);
                if (entry == null) break;

                if (entry.EntryType is not (TarEntryType.RegularFile or TarEntryType.V7RegularFile))
                    throw new InvalidOperationException($"Unsupported tar entry type: {entry.EntryType}");

                if (!IsSafeRelativePath(entry.Name, false, out var normalized) || normalized != entry.Name)
                    throw new InvalidOperationException($"Invalid tar entry path: {entry.Name}");
                if (!seen.Add(normalized))
                    throw new InvalidOperationException($"Duplicate tar entry: {normalized}");

                entryCount++;
                if (entryCount > MaxComicEntries)
                    throw new InvalidOperationException("Comic archive contains too many entries");
                if (entry.Length < 0 || entry.Length > MaxTaskSize)
                    throw new InvalidOperationException("Comic archive entry is too large");
                totalUncompressed += entry.Length;
                if (totalUncompressed > MaxTaskSize)
                    throw new InvalidOperationException("Comic archive uncompressed size exceeds the allowed limit");

                var destPath = Path.Combine(payloadDir, normalized);
                await using var dest = new FileStream(destPath, FileMode.CreateNew, FileAccess.Write, FileShare.None);
                if (entry.DataStream != null)
                {
                    var buffer = new byte[81920];
                    long written = 0;
                    int n;
                    while ((n = await entry.DataStream.ReadAsync(buffer, ct)) > 0)
                    {
                        written += n;
                        if (written > entry.Length)
                            throw new InvalidOperationException("Comic archive entry exceeded declared size");
                        await dest.WriteAsync(buffer.AsMemory(0, n), ct);
                    }
                }
            }

            await proc.WaitForExitAsync(ct);
            var stderr = await stderrTask;
            if (proc.ExitCode != 0)
                throw new InvalidOperationException($"xz extraction failed (exit {proc.ExitCode}): {stderr.Trim()}");
        }
        finally
        {
            if (!proc.HasExited)
            {
                try
                {
                    proc.Kill(entireProcessTree: true);
                }
                catch
                {
                    // ignored
                }
            }
        }
    }

    private static async Task CreateComicZipAsync(string payloadDir, string zipPath, CancellationToken ct)
    {
        var tmp = zipPath + ".tmp";
        if (File.Exists(tmp)) File.Delete(tmp);

        using (var fs = new FileStream(tmp, FileMode.Create, FileAccess.Write, FileShare.None))
        using (var zip = new ZipArchive(fs, ZipArchiveMode.Create, leaveOpen: false))
        {
            foreach (var file in Directory.EnumerateFiles(payloadDir, "*", SearchOption.AllDirectories)
                         .OrderBy(p => Path.GetRelativePath(payloadDir, p), StringComparer.Ordinal))
            {
                var entryName = Path.GetRelativePath(payloadDir, file).Replace(Path.DirectorySeparatorChar, '/');
                var entry = zip.CreateEntry(entryName, CompressionLevel.Fastest);
                await using var outStream = entry.Open();
                await using var inStream = new FileStream(file, FileMode.Open, FileAccess.Read, FileShare.Read);
                await inStream.CopyToAsync(outStream, ct);
            }
        }

        File.Move(tmp, zipPath, overwrite: true);
    }

    private async Task FinalizeComicAsync(TaskRecord task, CancellationToken ct)
    {
        var taskDir = GetTaskDir(task.Id);
        var payloadDir = GetPayloadDir(task.Id);
        var uploadDir = Path.Combine(taskDir, "upload");
        var archivePath = Path.Combine(uploadDir, "comic.tar.xz");
        var zipStaging = Path.Combine(taskDir, "achieve.zip");
        var extractedMarker = Path.Combine(taskDir, ".extracted");

        bool alreadyMoved = task.TargetId.HasValue &&
                            Directory.Exists(Path.Combine(ImageFolder, task.TargetId.Value.ToString())) &&
                            !Directory.Exists(payloadDir);

        Comic? comic = null;
        if (!alreadyMoved)
        {
            if (!File.Exists(extractedMarker))
            {
                if (!File.Exists(archivePath))
                    throw new InvalidOperationException("comic.tar.xz is missing");

                if (Directory.Exists(payloadDir))
                    Directory.Delete(payloadDir, true);
                await ExtractComicArchiveAsync(archivePath, payloadDir, ct);
                comic = await ValidateComicPayloadAsync(payloadDir, ct);
                await File.WriteAllTextAsync(extractedMarker, "ok", ct);
            }
            else
            {
                comic = await ValidateComicPayloadAsync(payloadDir, ct);
            }

            if (File.Exists(archivePath))
                File.Delete(archivePath);

            if (!string.IsNullOrWhiteSpace(comic.ComicName) && string.IsNullOrWhiteSpace(task.Name))
                task.Name = comic.ComicName;
            if (!string.IsNullOrWhiteSpace(comic.Author) && string.IsNullOrWhiteSpace(task.Author))
                task.Author = comic.Author;

            long payloadSize = Directory.EnumerateFiles(payloadDir, "*", SearchOption.AllDirectories)
                .Sum(p => new FileInfo(p).Length);
            long free = GetAvailableFreeSpace(_config.MediaRoot);
            if (free >= 0 && free - payloadSize < ReserveFreeSpace)
                throw new InvalidOperationException("Insufficient storage for comic archive");

            if (!File.Exists(zipStaging))
                await CreateComicZipAsync(payloadDir, zipStaging, ct);
        }

        await _commitLock.WaitAsync(ct);
        try
        {
            var latest = await FindTaskAsync(task.Id);
            if (latest == null || latest.Status != TaskStatus.Finalizing) return;
            if (!string.IsNullOrWhiteSpace(task.Name)) latest.Name = task.Name;
            if (!string.IsNullOrWhiteSpace(task.Author)) latest.Author = task.Author;

            Directory.CreateDirectory(ImageFolder);
            Directory.CreateDirectory(AchieveFolder);

            long targetId;
            string targetDir;
            if (latest.TargetId.HasValue)
            {
                targetId = latest.TargetId.Value;
                targetDir = Path.Combine(ImageFolder, targetId.ToString());
            }
            else
            {
                targetId = AllocateNumericId(ImageFolder);
                targetDir = Path.Combine(ImageFolder, targetId.ToString());
                latest.TargetId = targetId;
                latest.UpdatedAt = Now();
                await UpdateTaskRecordAsync(latest);
            }

            await EnsureDirectoryResourceAsync(AchieveFolder, 1, "rw,r-,r-");

            bool targetExists = Directory.Exists(targetDir);
            if (!targetExists)
            {
                if (!Directory.Exists(payloadDir))
                    throw new InvalidOperationException("Comic staging payload is missing");
                Directory.Move(payloadDir, targetDir);
            }
            else if (Directory.Exists(payloadDir))
            {
                throw new InvalidOperationException("Target comic directory already exists");
            }

            var zipTarget = Path.Combine(AchieveFolder, $"{targetId}.zip");
            if (!File.Exists(zipTarget))
            {
                if (!File.Exists(zipStaging))
                    throw new InvalidOperationException("Comic archive zip is missing");
                File.Move(zipStaging, zipTarget, overwrite: false);
            }

            await RegisterTreeAsync(targetDir, latest.Owner, latest.Permission);
            await RegisterResourcesAsync([zipTarget], latest.Owner, latest.Permission);
            await CompleteTaskAsync(latest, targetId);
        }
        finally
        {
            _commitLock.Release();
        }
    }
}
