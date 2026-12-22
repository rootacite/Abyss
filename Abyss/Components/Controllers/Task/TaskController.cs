using Abyss.Components.Services.Media;
using Abyss.Components.Static;
using Abyss.Model.Media;
using Microsoft.AspNetCore.Mvc;

namespace Abyss.Components.Controllers.Task;

[ApiController]
[Route("api/[controller]")]
public class TaskController(TaskService taskService) : BaseController
{
    private async Task<IActionResult> HandleAsync(Func<Task<IActionResult>> action)
    {
        try
        {
            return await action();
        }
        catch (TaskServiceException ex)
        {
            return StatusCode(ex.StatusCode, new { message = ex.Message });
        }
    }

    [HttpGet]
    public async Task<IActionResult> Query()
    {
        // If the token is invalid, an empty list will be returned, which is part of the design
        return Ok(await taskService.QueryAsync(Token, Ip));
    }

    [HttpPost]
    public Task<IActionResult> Create([FromBody] TaskCreation creation)
    {
        return HandleAsync(async () =>
        {
            var r = await taskService.CreateAsync(Token, Ip, creation);
            return Ok(r);
        });
    }

    [HttpGet("{id:long}")]
    public Task<IActionResult> GetTask(long id)
    {
        return HandleAsync(async () =>
        {
            var r = await taskService.GetTaskAsync(id, Token, Ip);
            return Ok(r);
        });
    }

    [HttpPut("{id:long}/files/{fileId:long}/chunks/{chipId}")]
    [RequestSizeLimit(24 * 1024 * 1024)]
    public Task<IActionResult> UploadChunk(long id, long fileId, uint chipId)
    {
        return HandleAsync(async () =>
        {
            var chunkSha256 = Request.Headers["X-Chunk-Sha256"].ToString();
            var r = await taskService.UploadChunkAsync(
                id,
                fileId,
                chipId,
                Request.Body,
                Request.ContentLength,
                chunkSha256,
                Token,
                Ip,
                HttpContext.RequestAborted);
            return Ok(r);
        });
    }

    [HttpPost("{id:long}/complete")]
    public Task<IActionResult> Complete(long id)
    {
        return HandleAsync(async () =>
        {
            var r = await taskService.CompleteAsync(id, Token, Ip);
            return StatusCode(StatusCodes.Status202Accepted, r);
        });
    }

    [HttpDelete("{id:long}")]
    public Task<IActionResult> DeleteTask(long id)
    {
        return HandleAsync(async () =>
        {
            await taskService.CancelAsync(id, Token, Ip);
            return Ok(new { message = "Canceled" });
        });
    }
}
