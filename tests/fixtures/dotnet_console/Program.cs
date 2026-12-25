// The console test program of the fixture: it has no test framework, and its exit code is the result of its checks.
using System.Reflection;
using GreetingReferenceFixture;

namespace GreetingConsoleFixture;

public static class Greeting
{
    public static string For(string name) => $"Hello, {name}";
}

public static class Program
{
    public static int Main()
    {
        var failed = 0;
        Check("greets by name", "Hello, CI", Greeting.For("CI"), ref failed);
        var assembly = typeof(Program).Assembly;
        var configuration = assembly.GetCustomAttribute<AssemblyConfigurationAttribute>()?.Configuration;
        Check("runs in the repository root", "True", File.Exists("tests/fixtures/dotnet_console/Program.cs").ToString(), ref failed);
        Check("built in FaultTests", "FaultTests", configuration ?? "", ref failed);
        var targetDirectory = new DirectoryInfo(AppContext.BaseDirectory);
        Check("uses the property to find the output", "Fault Tests", targetDirectory.Parent?.Name ?? "", ref failed);
        Check("runs from the FaultTests output", "FaultTests", targetDirectory.Parent?.Parent?.Name ?? "", ref failed);
#if FIXTURE_VARIANT
        var properties = assembly.GetCustomAttributes<AssemblyMetadataAttribute>().ToDictionary(item => item.Key, item => item.Value);
        Check("preserves the literal property", """  left;UnexpectedProperty=assigned,--verbosity quiet %3B $(Configuration) "quoted" \ right  """,
            properties["FixtureLiteral"] ?? "", ref failed);
        Check("sets no additional property", "", properties["UnexpectedProperty"] ?? "", ref failed);
#else
        Check("compiles the fault variant", "fault", "ordinary", ref failed);
#endif
        Check("compiles the referenced fault variant", "fault", VariantReference.CompiledVariant, ref failed);
        Console.WriteLine(failed == 0 ? "All checks passed." : $"{failed} check(s) failed.");
        return failed == 0 ? 0 : 1;
    }

    private static void Check(string name, string expected, string actual, ref int failed)
    {
        if (expected == actual)
        {
            Console.WriteLine($"passed: {name}");
            return;
        }
        Console.WriteLine($"failed: {name}: expected \"{expected}\", found \"{actual}\"");
        failed++;
    }
}
