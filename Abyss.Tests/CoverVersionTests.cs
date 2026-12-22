using Abyss.Components.Services.Media;
using Abyss.Model.Media;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using Xunit;

namespace Abyss.Tests;

public class CoverVersionTests
{
    [Fact]
    public void ComputeFileVersion_ReturnsNullWhenMissing()
    {
        var missing = Path.Combine(Path.GetTempPath(), $"abyss-missing-{Guid.NewGuid():N}.jpg");
        Assert.Null(VideoService.ComputeFileVersion(missing));
    }

    [Fact]
    public void ComputeFileVersion_ChangesWhenFileIsUpdated()
    {
        var temp = Path.Combine(Path.GetTempPath(), $"abyss-cover-{Guid.NewGuid():N}.jpg");
        try
        {
            File.WriteAllBytes(temp, [1, 2, 3]);
            var v1 = VideoService.ComputeFileVersion(temp);
            Assert.NotNull(v1);

            File.WriteAllBytes(temp, [1, 2, 3, 4, 5]);
            File.SetLastWriteTimeUtc(temp, DateTime.UtcNow.AddSeconds(5));
            var v2 = VideoService.ComputeFileVersion(temp);
            Assert.NotNull(v2);
            Assert.NotEqual(v1, v2);
        }
        finally
        {
            if (File.Exists(temp)) File.Delete(temp);
        }
    }

    [Fact]
    public void CoverVersion_IsIgnoredWhenNull_AndSerializedWhenPresent()
    {
        var video = new Video { Name = "ep1" };
        var withoutVersion = JObject.Parse(JsonConvert.SerializeObject(video));
        Assert.False(withoutVersion.ContainsKey("cover_version"));

        video.CoverVersion = "abc-123";
        var withVersion = JObject.Parse(JsonConvert.SerializeObject(video));
        Assert.Equal("abc-123", withVersion["cover_version"]?.Value<string>());

        var comic = new Comic { ComicName = "c1" };
        var comicWithoutVersion = JObject.Parse(JsonConvert.SerializeObject(comic));
        Assert.False(comicWithoutVersion.ContainsKey("cover_version"));
    }
}
