using System.Text.RegularExpressions;
using Abyss.Components.Services.Misc;
using Abyss.Components.Static;
using Abyss.Model.Media;
using Microsoft.AspNetCore.Mvc;
using Newtonsoft.Json;

namespace Abyss.Components.Services.Media;

public class ComicService(ResourceService rs, ConfigureService config)
{
    public readonly string ImageFolder = Path.Combine(config.MediaRoot, "Images");

    public async Task<bool> InitAsync(string token, string owner, string ip)
        => await rs.Initialize(ImageFolder, token, owner, ip);

    public async Task<string[]?> QueryCollections(string token, string ip)
        => (await rs.Query(ImageFolder, token, ip))?
            .Where(x => Regex.Match(x, @"^-?\d+$").Success)
            .ToArray();

    private static Comic? ParseComicWithCoverVersion(string summaryPath, string? json)
    {
        if (json == null) return null;
        var comic = JsonConvert.DeserializeObject<Comic>(json);
        if (comic == null) return null;
        var dir = Path.GetDirectoryName(summaryPath);
        var coverName = !string.IsNullOrEmpty(comic.Cover) ? comic.Cover : comic.List.FirstOrDefault();
        if (!string.IsNullOrEmpty(dir) && !string.IsNullOrEmpty(coverName))
        {
            var coverPath = Helpers.SafePathCombine(dir, coverName);
            comic.CoverVersion = VideoService.ComputeFileVersion(coverPath);
        }
        return comic;
    }

    public async Task<string?> Query(string id, string token, string ip)
    {
        var d = Helpers.SafePathCombine(ImageFolder, [id, "summary.json"]);
        if (d == null) return null;
        var raw = await rs.GetString(d, token, ip);
        if (raw == null) return null;
        try
        {
            var comic = ParseComicWithCoverVersion(d, raw);
            return comic != null ? JsonConvert.SerializeObject(comic) : raw;
        }
        catch
        {
            return raw;
        }
    }

    public async Task<Comic?[]> QueryBulk(string token, string[] id, string ip)
    {
        var db = id.Select(x => Helpers.SafePathCombine(ImageFolder, [x, "summary.json"])).ToArray();
        if (db.Any(x => x == null))
            return [];
        
        var sm = await rs.GetAllString(db!, token, ip);
        return sm.Select(x => ParseComicWithCoverVersion(x.Key, x.Value)).ToArray();
    }

    public async Task<bool> Bookmark(string id, string token, Bookmark bookmark, string ip)
    {
        var d = Helpers.SafePathCombine(ImageFolder, [id, "summary.json"]);
        if (d == null) 
            return false;
        
        Comic c = JsonConvert.DeserializeObject<Comic>(await File.ReadAllTextAsync(d))!;
        
        var bookmarkPage = Helpers.SafePathCombine(ImageFolder, [id, bookmark.Page]);
        if (File.Exists(bookmarkPage))
        {
            c.Bookmarks.Add(bookmark);
            var o = JsonConvert.SerializeObject(c);
            return await rs.UpdateString(d, token, ip, o);
        }
        
        return false;
    }

    public async Task<PhysicalFileResult?> Page(string id, string file, string token, string ip)
    {
        var d = Helpers.SafePathCombine(ImageFolder, [id, file]);
        if (d != null)
        {
            return await rs.Get(d, token, ip, "image/jpeg");
        }

        return null;
    }

    public async Task<PhysicalFileResult?> Achieve(string id, string token, string ip)
    {
        if (Helpers.SafePathCombine(ImageFolder, [".achieve", $"{id}.zip"]) is { } d)
        {
            return await rs.Get(d, token, ip, "application/zip");
        }
        
        return null;
    }
}