namespace Lab3;

// Reads optional --key value parameters from the command line (for example --broadcast 192.168.43.255).
public static class Args
{
    public static string Get(string[] args, string name, string defaultValue)
    {
        int index = Array.IndexOf(args, "--" + name);
        if (index >= 0 && index + 1 < args.Length)
            return args[index + 1];
        return defaultValue;
    }

    public static int GetInt(string[] args, string name, int defaultValue, int min, int max)
    {
        string text = Get(args, name, defaultValue.ToString());
        if (int.TryParse(text, out int value) && value >= min && value <= max)
            return value;

        Console.WriteLine($"--{name} must be a number from {min} to {max}, not '{text}'");
        Environment.Exit(1);
        return 0;
    }
}
