using Abyss.Components.Services.Misc;
using Abyss.Components.Services.Security;
using Microsoft.Extensions.Caching.Memory;
using Microsoft.Extensions.Logging.Abstractions;
using SQLite;
using Xunit;

namespace Abyss.Tests;

public class UserAvatarTests
{
    private static readonly byte[] TinyPng =
    [
        0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A,
        0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52
    ];

    private static readonly byte[] TinyJpeg = [0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10];

    private static readonly byte[] TinyWebP =
    [
        (byte)'R', (byte)'I', (byte)'F', (byte)'F',
        0x10, 0x00, 0x00, 0x00,
        (byte)'W', (byte)'E', (byte)'B', (byte)'P',
        (byte)'V', (byte)'P', (byte)'8', (byte)' '
    ];

    [Fact]
    public void TryNormalizeAvatarBase64_EmptyClears()
    {
        Assert.True(UserService.TryNormalizeAvatarBase64(null, out var n1));
        Assert.Equal("", n1);
        Assert.True(UserService.TryNormalizeAvatarBase64("   ", out var n2));
        Assert.Equal("", n2);
    }

    [Fact]
    public void TryNormalizeAvatarBase64_AcceptsSupportedImageFormatsAndStripsDataUri()
    {
        var pngB64 = Convert.ToBase64String(TinyPng);
        Assert.True(UserService.TryNormalizeAvatarBase64($"data:image/png;base64,{pngB64}\n", out var outPng));
        Assert.Equal(pngB64, outPng);

        var jpegB64 = Convert.ToBase64String(TinyJpeg);
        Assert.True(UserService.TryNormalizeAvatarBase64(jpegB64, out var outJpeg));
        Assert.Equal(jpegB64, outJpeg);

        var webpB64 = Convert.ToBase64String(TinyWebP);
        Assert.True(UserService.TryNormalizeAvatarBase64(webpB64, out var outWebp));
        Assert.Equal(webpB64, outWebp);
    }

    [Fact]
    public void TryNormalizeAvatarBase64_RejectsInvalidAndOversized()
    {
        Assert.False(UserService.TryNormalizeAvatarBase64("not-valid-base64!!!", out _));
        Assert.False(UserService.TryNormalizeAvatarBase64(Convert.ToBase64String("hello world"u8.ToArray()), out _));

        var oversized = new byte[UserService.MaxAvatarBytes + 1];
        Array.Copy(TinyPng, oversized, TinyPng.Length);
        Assert.False(UserService.TryNormalizeAvatarBase64(Convert.ToBase64String(oversized), out _));
    }

    [Fact]
    public async Task UserService_MigratesLegacyTableAndPersistsAvatar()
    {
        var dbPath = Path.Combine(Path.GetTempPath(), $"abyss_avatar_test_{Guid.NewGuid():N}.db");
        try
        {
            // Simulate legacy Users table without Avatar column.
            var legacy = new SQLiteAsyncConnection(dbPath, SQLiteOpenFlags.ReadWrite | SQLiteOpenFlags.Create);
            await legacy.ExecuteAsync(
                "CREATE TABLE Users (Uuid INTEGER PRIMARY KEY AUTOINCREMENT, Username TEXT NOT NULL UNIQUE, ParentId INTEGER NOT NULL, PublicKey TEXT NOT NULL, Privilege INTEGER NOT NULL)");
            await legacy.ExecuteAsync(
                "INSERT INTO Users (Username, ParentId, PublicKey, Privilege) VALUES ('acite', 0, 'pubkey', 100)");
            await legacy.CloseAsync();

            var confPath = Path.Combine(Path.GetTempPath(), $"abyss_conf_missing_{Guid.NewGuid():N}.conf");
            var config = new ConfigureService(confPath, createIfMissing: false)
            {
                UserDatabase = dbPath,
                DebugMode = "Production"
            };
            using var cache = new MemoryCache(new MemoryCacheOptions());
            var service = new UserService(NullLogger<UserService>.Instance, config, cache);

            Assert.Equal("", await service.GetAvatarAsync(1));

            var pngB64 = Convert.ToBase64String(TinyPng);
            var (ok, err, saved) = await service.SetAvatarAsync(1, pngB64);
            Assert.True(ok, err);
            Assert.Equal(pngB64, saved);

            // Re-open raw DB to prove persistence in user.db.
            var verify = new SQLiteAsyncConnection(dbPath, SQLiteOpenFlags.ReadOnly);
            var stored = await verify.ExecuteScalarAsync<string>("SELECT Avatar FROM Users WHERE Uuid = 1");
            await verify.CloseAsync();
            Assert.Equal(pngB64, stored);

            // Clearing works too.
            var (clearOk, clearErr, cleared) = await service.SetAvatarAsync(1, "");
            Assert.True(clearOk, clearErr);
            Assert.Equal("", cleared);
            Assert.Equal("", await service.GetAvatarAsync(1));
        }
        finally
        {
            if (File.Exists(dbPath))
                File.Delete(dbPath);
        }
    }
}
