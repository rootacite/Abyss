namespace Abyss.Model.Media;

public class TaskFileSpec
{
    public string Path { get; set; } = "";

    public long Size { get; set; }

    public string Sha256 { get; set; } = "";
}

public class TaskCreation
{
    public TaskType Type { get; set; }

    public string Klass { get; set; } = "";

    public string Name { get; set; } = "";

    public string Author { get; set; } = "";

    public string Group { get; set; } = "";

    public string? Permission { get; set; }

    public List<TaskFileSpec> Files { get; set; } = new();
}

public class ChipDesc
{
    public uint Id { get; set; }

    public long Addr { get; set; }

    public long Size { get; set; }
}

public class TaskFileDesc
{
    public long FileId { get; set; }

    public string Path { get; set; } = "";

    public long Size { get; set; }

    public string Sha256 { get; set; } = "";

    public List<uint> VerifiedChipIds { get; set; } = new();
}

public class TaskCreationResponse
{
    public long Id { get; set; }

    public TaskType Type { get; set; }

    public TaskStatus Status { get; set; }

    public long ChunkSize { get; set; }

    public List<TaskFileDesc> Files { get; set; } = new();
}

public class TaskSummary
{
    public long Id { get; set; }

    public TaskType Type { get; set; }

    public TaskStatus Status { get; set; }

    public string Klass { get; set; } = "";

    public string Name { get; set; } = "";

    public long TotalSize { get; set; }

    public long UploadedSize { get; set; }

    public long? TargetId { get; set; }

    public string? Error { get; set; }

    public long CreatedAt { get; set; }

    public long UpdatedAt { get; set; }
}

public class TaskDetailResponse : TaskSummary
{
    public long ChunkSize { get; set; }

    public List<TaskFileDesc> Files { get; set; } = new();
}

public class TaskChunkResponse
{
    public long FileId { get; set; }

    public uint ChipId { get; set; }

    public string Sha256 { get; set; } = "";

    public ChipState State { get; set; }
}

public class TaskCompleteResponse
{
    public long Id { get; set; }

    public TaskStatus Status { get; set; }
}
