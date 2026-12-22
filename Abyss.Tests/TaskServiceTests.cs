using System.Diagnostics;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using Abyss.Components.Services.Media;
using Abyss.Components.Services.Misc;
using Abyss.Components.Services.Security;
using Abyss.Components.Tools;
using Abyss.Model.Media;
using Microsoft.Extensions.Caching.Memory;
using Microsoft.Extensions.Logging.Abstractions;
using Xunit;
using TaskStatus = Abyss.Model.Media.TaskStatus;

namespace Abyss.Tests;

public class TaskServiceTests
{
    private const string Ip = "127.0.0.1";

    private static (TaskService Service, ConfigureService Config, ResourceDatabaseService Db, UserService User, string Root) CreateTempService()
    {
        var root = Path.Combine(Path.GetTempPath(), "abyss-task-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        var confPath = Path.Combine(root, "abyss.conf");
        var config = new ConfigureService(confPath, createIfMissing: false)
        {
            MediaRoot = root,
            DebugMode = "Production",
            UserDatabase = Path.Combine(root, "user.db"),
            RaDatabase = Path.Combine(root, "ra.db"),
            TaskDatabase = Path.Combine(root, "tasks.db"),
        };

        var db = new ResourceDatabaseService(config, NullLogger<ResourceDatabaseService>.Instance);
        var user = new UserService(NullLogger<UserService>.Instance, config, new MemoryCache(new MemoryCacheOptions()));
        var service = new TaskService(NullLogger<TaskService>.Instance, config, db, user);
        return (service, config, db, user, root);
    }

    private static string Sha256Hex(byte[] data)
        => Convert.ToHexString(SHA256.HashData(data)).ToLowerInvariant();

    [Fact]
    public void SliceFileHandlesZeroAndPartialChunks()
    {
        Assert.Empty(TaskService.SliceFile(0));
        var one = TaskService.SliceFile(TaskService.MaxChunkSize);
        Assert.Single(one);
        Assert.Equal(0L, one[0].Addr);
        Assert.Equal(TaskService.MaxChunkSize, one[0].Size);

        var two = TaskService.SliceFile(TaskService.MaxChunkSize + 5);
        Assert.Equal(2, two.Count);
        Assert.Equal(0u, two[0].Id);
        Assert.Equal(0L, two[0].Addr);
        Assert.Equal(TaskService.MaxChunkSize, two[1].Addr);
        Assert.Equal(5, two[1].Size);

        var maxTask = TaskService.SliceFile(TaskService.MaxTaskSize);
        Assert.Equal(TaskService.MaxTaskSize, maxTask.Sum(c => c.Size));
        Assert.Equal((TaskService.MaxTaskSize + TaskService.MaxChunkSize - 1) / TaskService.MaxChunkSize, maxTask.Count);
    }

    [Fact]
    public void SafeRelativePathRejectsTraversalAndBackslash()
    {
        Assert.True(TaskService.IsSafeRelativePath("gallery/0.jpg", true, out var n));
        Assert.Equal("gallery/0.jpg", n);
        Assert.False(TaskService.IsSafeRelativePath("../evil", true, out _));
        Assert.False(TaskService.IsSafeRelativePath("gallery/../evil", true, out _));
        Assert.False(TaskService.IsSafeRelativePath("/etc/passwd", true, out _));
        Assert.False(TaskService.IsSafeRelativePath("gallery\\0.jpg", true, out _));
        Assert.False(TaskService.IsSafeRelativePath(".hidden", true, out _));
        Assert.False(TaskService.IsSafeRelativePath("gallery/0.jpg", false, out _));
    }

    [Fact]
    public void VideoManifestRequiresCoverAndCoreFiles()
    {
        var specs = new List<TaskFileSpec>
        {
            new() { Path = "video.mp4", Size = 10 },
            new() { Path = "summary.json", Size = 2 },
        };
        var ex = Assert.Throws<TaskServiceException>(() => TaskService.ValidateCreationFiles(TaskType.Video, specs));
        Assert.Equal(400, ex.StatusCode);
        Assert.Contains("cover.jpg", ex.Message);

        specs.Add(new TaskFileSpec { Path = "cover.jpg", Size = 3 });
        specs.Add(new TaskFileSpec { Path = "gallery/0.jpg", Size = 4 });
        specs.Add(new TaskFileSpec { Path = "subtitle.vtt", Size = 1 });
        var ok = TaskService.ValidateCreationFiles(TaskType.Video, specs);
        Assert.Equal(5, ok.Count);
    }

    [Fact]
    public void ComicManifestRequiresSingleArchive()
    {
        var ok = TaskService.ValidateCreationFiles(TaskType.Image, [new TaskFileSpec { Path = "comic.tar.xz", Size = 10 }]);
        Assert.Single(ok);
        Assert.Throws<TaskServiceException>(() =>
            TaskService.ValidateCreationFiles(TaskType.Image, [new TaskFileSpec { Path = "other.tar.xz", Size = 10 }]));
        Assert.Throws<TaskServiceException>(() => TaskService.ValidateCreationFiles(TaskType.Image, [
            new TaskFileSpec { Path = "comic.tar.xz", Size = 10 },
            new TaskFileSpec { Path = "summary.json", Size = 2 },
        ]));
    }

    [Fact]
    public void ManifestRejectsOversizedFiles()
    {
        Assert.Throws<TaskServiceException>(() => TaskService.ValidateCreationFiles(
            TaskType.Image,
            [new TaskFileSpec { Path = "comic.tar.xz", Size = TaskService.MaxTaskSize + 1 }]));
    }

    [Fact]
    public async Task ReadHeadersPreservesBinaryBodyBytes()
    {
        var body = new byte[9000];
        new Random(1234).NextBytes(body);
        var header = Encoding.ASCII.GetBytes(
            "PUT http://localhost:80/api/Task/1/files/2/chunks/0 HTTP/1.1\r\n" +
            "Host: localhost:80\r\nContent-Length: 9000\r\n\r\n");
        using var ms = new MemoryStream();
        ms.Write(header);
        ms.Write(body);
        ms.Position = 0;

        var head = await HttpReader.ReadHeadersAsync(ms, CancellationToken.None);
        Assert.NotNull(head);
        Assert.Equal("PUT", head!.Method);
        Assert.Equal("http://localhost:80/api/Task/1/files/2/chunks/0", head.Target);
        Assert.Equal("9000", head.Headers["Content-Length"]);

        using var collected = new MemoryStream();
        collected.Write(head.LeftoverBytes);
        await ms.CopyToAsync(collected);
        Assert.Equal(body, collected.ToArray());
    }

    [Fact]
    public async Task VideoLifecycleCreateUploadAndFinalize()
    {
        var (service, config, db, user, root) = CreateTempService();
        try
        {
            Directory.CreateDirectory(Path.Combine(root, "Videos"));
            Directory.CreateDirectory(Path.Combine(root, "Images"));
            Directory.CreateDirectory(Path.Combine(root, "Tasks"));
            var token = user.CreateToken(1, Ip, TimeSpan.FromHours(1));

            var contents = new Dictionary<string, byte[]>
            {
                ["video.mp4"] = Encoding.UTF8.GetBytes("fake-video-content-0123456789"),
                ["summary.json"] = Encoding.UTF8.GetBytes(
                    "{\"name\":\"Old Name\",\"duration\":1234,\"gallery\":[\"0.jpg\"],\"comment\":[],\"star\":false,\"like\":0,\"author\":\"Old Author\",\"group\":\"Old Group\"}"),
                ["cover.jpg"] = Encoding.UTF8.GetBytes("fake-cover-image"),
                ["gallery/0.jpg"] = Encoding.UTF8.GetBytes("gallery-image-0"),
                ["subtitle.vtt"] = Encoding.UTF8.GetBytes("WEBVTT\n"),
            };

            var creation = new TaskCreation
            {
                Type = TaskType.Video,
                Klass = "Animation",
                Name = "New Name",
                Author = "New Author",
                Group = "New Group",
                Permission = "rw,r-,--",
                Files = contents.Select(kv => new TaskFileSpec
                {
                    Path = kv.Key,
                    Size = kv.Value.Length,
                    Sha256 = Sha256Hex(kv.Value),
                }).ToList(),
            };

            var created = await service.CreateAsync(token, Ip, creation);
            Assert.True(created.Id > 0);
            Assert.Equal(TaskService.MaxChunkSize, created.ChunkSize);

            var pathToBytes = contents.ToDictionary(
                kv => kv.Key == "video.mp4" ? "video.mp4" : kv.Key,
                kv => kv.Value);
            foreach (var fdesc in created.Files)
            {
                var bytes = pathToBytes[fdesc.Path];
                var chips = TaskService.SliceFile(bytes.Length);
                foreach (var chip in chips)
                {
                    var chunk = bytes.AsSpan((int)chip.Addr, (int)chip.Size).ToArray();
                    var resp = await service.UploadChunkAsync(
                        created.Id, fdesc.FileId, chip.Id,
                        new MemoryStream(chunk), chunk.Length, Sha256Hex(chunk), token, Ip);
                    Assert.Equal(ChipState.Verified, resp.State);

                    // Idempotent retransmission should succeed
                    var resp2 = await service.UploadChunkAsync(
                        created.Id, fdesc.FileId, chip.Id,
                        new MemoryStream(chunk), chunk.Length, Sha256Hex(chunk), token, Ip);
                    Assert.Equal(ChipState.Verified, resp2.State);
                }
            }

            var detail = await service.GetTaskAsync(created.Id, token, Ip);
            Assert.Equal(TaskStatus.Uploading, detail.Status);
            Assert.Equal(detail.TotalSize, detail.UploadedSize);

            var complete = await service.CompleteAsync(created.Id, token, Ip);
            Assert.Equal(TaskStatus.Finalizing, complete.Status);
            await service.FinalizeTaskAsync(created.Id);

            detail = await service.GetTaskAsync(created.Id, token, Ip);
            Assert.Equal(TaskStatus.Completed, detail.Status);
            Assert.Equal(1, detail.TargetId);

            var target = Path.Combine(root, "Videos", "Animation", "1");
            Assert.True(Directory.Exists(target));
            Assert.Equal(contents["video.mp4"], await File.ReadAllBytesAsync(Path.Combine(target, "video.mp4")));
            Assert.Equal(contents["cover.jpg"], await File.ReadAllBytesAsync(Path.Combine(target, "cover.jpg")));
            Assert.Equal(contents["gallery/0.jpg"], await File.ReadAllBytesAsync(Path.Combine(target, "gallery", "0.jpg")));
            Assert.Equal(contents["subtitle.vtt"], await File.ReadAllBytesAsync(Path.Combine(target, "subtitle.vtt")));

            var summary = Newtonsoft.Json.Linq.JObject.Parse(await File.ReadAllTextAsync(Path.Combine(target, "summary.json")));
            Assert.Equal("New Name", summary.Value<string>("name"));
            Assert.Equal("New Author", summary.Value<string>("author"));
            Assert.Equal("New Group", summary.Value<string>("group"));
            Assert.Equal(1234, summary.Value<long>("duration"));

            var pageAttr = await db.GetResourceAttributeByUidAsync(
                ResourceDatabaseService.Uid("Videos/Animation/1/summary.json"));
            Assert.NotNull(pageAttr);
            Assert.Equal(1, pageAttr!.Owner);
            Assert.Equal("rw,r-,--", pageAttr.Permission);

            var classAttr = await db.GetResourceAttributeByUidAsync(
                ResourceDatabaseService.Uid("Videos/Animation"));
            Assert.NotNull(classAttr);
            Assert.Equal("rw,r-,r-", classAttr!.Permission);

            Assert.False(Directory.Exists(Path.Combine(root, "Tasks", created.Id.ToString())));
        }
        finally
        {
            service.Dispose();
            if (Directory.Exists(root)) Directory.Delete(root, true);
        }
    }

    [Fact]
    public async Task ComicLifecycleExtractsAndBuildsAchieveZip()
    {
        var (service, config, db, user, root) = CreateTempService();
        try
        {
            Directory.CreateDirectory(Path.Combine(root, "Videos"));
            Directory.CreateDirectory(Path.Combine(root, "Images"));
            Directory.CreateDirectory(Path.Combine(root, "Tasks"));
            var token = user.CreateToken(1, Ip, TimeSpan.FromHours(1));

            var srcDir = Path.Combine(root, "comic-src");
            Directory.CreateDirectory(srcDir);
            var page1 = Encoding.UTF8.GetBytes("page-one");
            var page2 = Encoding.UTF8.GetBytes("page-two");
            var summaryBytes = Encoding.UTF8.GetBytes(
                "{\"comic_name\":\"Test Comic\",\"page_count\":2,\"cover\":\"\",\"bookmarks\":[],\"author\":\"Tester\",\"tags\":[\"tag1\"],\"list\":[\"0001.jpg\",\"0002.jpg\"]}");
            await File.WriteAllBytesAsync(Path.Combine(srcDir, "0001.jpg"), page1);
            await File.WriteAllBytesAsync(Path.Combine(srcDir, "0002.jpg"), page2);
            await File.WriteAllBytesAsync(Path.Combine(srcDir, "summary.json"), summaryBytes);

            var archivePath = Path.Combine(root, "comic.tar.xz");
            var psi = new ProcessStartInfo("tar")
            {
                UseShellExecute = false,
                RedirectStandardError = true,
                RedirectStandardOutput = true,
            };
            psi.ArgumentList.Add("-cJf");
            psi.ArgumentList.Add(archivePath);
            psi.ArgumentList.Add("-C");
            psi.ArgumentList.Add(srcDir);
            psi.ArgumentList.Add("summary.json");
            psi.ArgumentList.Add("0001.jpg");
            psi.ArgumentList.Add("0002.jpg");
            using (var proc = Process.Start(psi)!)
            {
                var stderr = await proc.StandardError.ReadToEndAsync();
                await proc.WaitForExitAsync();
                Assert.True(proc.ExitCode == 0, $"tar failed: {stderr}");
            }

            var archiveBytes = await File.ReadAllBytesAsync(archivePath);
            var creation = new TaskCreation
            {
                Type = TaskType.Image,
                Permission = "rw,r-,--",
                Files = [new TaskFileSpec
                {
                    Path = "comic.tar.xz",
                    Size = archiveBytes.Length,
                    Sha256 = Sha256Hex(archiveBytes),
                }],
            };

            var created = await service.CreateAsync(token, Ip, creation);
            var fdesc = Assert.Single(created.Files);
            var chips = TaskService.SliceFile(archiveBytes.Length);
            foreach (var chip in chips)
            {
                var chunk = archiveBytes.AsSpan((int)chip.Addr, (int)chip.Size).ToArray();
                await service.UploadChunkAsync(
                    created.Id, fdesc.FileId, chip.Id,
                    new MemoryStream(chunk), chunk.Length, Sha256Hex(chunk), token, Ip);
            }

            await service.CompleteAsync(created.Id, token, Ip);
            await service.FinalizeTaskAsync(created.Id);

            var detail = await service.GetTaskAsync(created.Id, token, Ip);
            Assert.Equal(TaskStatus.Completed, detail.Status);
            Assert.Equal(1, detail.TargetId);

            var target = Path.Combine(root, "Images", "1");
            Assert.Equal(page1, await File.ReadAllBytesAsync(Path.Combine(target, "0001.jpg")));
            Assert.Equal(page2, await File.ReadAllBytesAsync(Path.Combine(target, "0002.jpg")));
            Assert.Equal(summaryBytes, await File.ReadAllBytesAsync(Path.Combine(target, "summary.json")));

            var zipPath = Path.Combine(root, "Images", ".achieve", "1.zip");
            Assert.True(File.Exists(zipPath));
            using (var zip = ZipFile.OpenRead(zipPath))
            {
                var names = zip.Entries.Select(e => e.FullName).OrderBy(x => x).ToList();
                Assert.Equal(["0001.jpg", "0002.jpg", "summary.json"], names);
                using var entryStream = zip.GetEntry("0001.jpg")!.Open();
                using var ms = new MemoryStream();
                await entryStream.CopyToAsync(ms);
                Assert.Equal(page1, ms.ToArray());
            }

            Assert.NotNull(await db.GetResourceAttributeByUidAsync(
                ResourceDatabaseService.Uid("Images/.achieve")));
            Assert.NotNull(await db.GetResourceAttributeByUidAsync(
                ResourceDatabaseService.Uid("Images/.achieve/1.zip")));
            Assert.NotNull(await db.GetResourceAttributeByUidAsync(
                ResourceDatabaseService.Uid("Images/1/0001.jpg")));
            Assert.NotNull(await db.GetResourceAttributeByUidAsync(
                ResourceDatabaseService.Uid("Images/1")));
        }
        finally
        {
            service.Dispose();
            if (Directory.Exists(root)) Directory.Delete(root, true);
        }
    }
}
