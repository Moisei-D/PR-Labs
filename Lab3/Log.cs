using System.Net;

namespace Lab3;

// Writes one line per sent, received or dropped datagram to the peer's log file:
// time, direction (SEND / RECV / DROP), endpoint, message kind and datagram size in bytes.
public sealed class DatagramLog : IDisposable
{
    private readonly object gate = new object();
    private readonly StreamWriter writer;

    public string FilePath { get; }

    public DatagramLog(string path)
    {
        FilePath = path;
        string? directory = Path.GetDirectoryName(path);
        if (!string.IsNullOrEmpty(directory))
            Directory.CreateDirectory(directory);

        FileStream stream = new FileStream(path, FileMode.Create, FileAccess.Write, FileShare.ReadWrite);
        writer = new StreamWriter(stream) { AutoFlush = true };
    }

    public void Write(string action, EndPoint endpoint, string kind, int bytes)
    {
        lock (gate)
        {
            writer.WriteLine($"{DateTime.Now:HH:mm:ss.fff}  {action,-4}  {endpoint,-21}  {kind,-16}  {bytes,5} B");
        }
    }

    public void Dispose()
    {
        lock (gate)
        {
            writer.Dispose();
        }
    }
}
