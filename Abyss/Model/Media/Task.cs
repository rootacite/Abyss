using SQLite;

namespace Abyss.Model.Media;

public enum TaskType
{
    Video = 1,
    Image = 2
}

public enum TaskStatus
{
    Created = 0,
    Uploading = 1,
    Finalizing = 2,
    Completed = 3,
    Failed = 4,
    Canceled = 5,
    Expired = 6
}

[Table("Tasks")]
public class TaskRecord
{
    [PrimaryKey, AutoIncrement]
    public long Id { get; set; }

    [Indexed]
    public int Owner { get; set; }

    public TaskType Type { get; set; }

    public TaskStatus Status { get; set; }

    public string Class { get; set; } = "";

    public string Name { get; set; } = "";

    public string Author { get; set; } = "";

    public string GroupName { get; set; } = "";

    public string Permission { get; set; } = "rw,--,--";

    public long TotalSize { get; set; }

    public long? TargetId { get; set; }

    public string? ErrorMessage { get; set; }

    public long CreatedAt { get; set; }

    public long UpdatedAt { get; set; }

    public long ExpiresAt { get; set; }
}

[Table("TaskFiles")]
public class TaskFileRecord
{
    [PrimaryKey, AutoIncrement]
    public long Id { get; set; }

    [Indexed]
    public long TaskId { get; set; }

    public string Path { get; set; } = "";

    public long Size { get; set; }

    public string Sha256 { get; set; } = "";

    public bool IsArchive { get; set; }
}

[Table("TaskChips")]
public class TaskChipRecord
{
    [PrimaryKey, AutoIncrement]
    public long Id { get; set; }

    [Indexed]
    public long TaskId { get; set; }

    [Indexed]
    public long FileId { get; set; }

    public uint ChipId { get; set; }

    public long Addr { get; set; }

    public long Size { get; set; }

    public string Sha256 { get; set; } = "";

    public ChipState State { get; set; }

    public long UpdatedAt { get; set; }
}
