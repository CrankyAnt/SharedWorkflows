using System.Reflection;
using GreetingReferenceFixture;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace GreetingFixture;

[TestClass]
public class GreetingTests
{
#if FIXTURE_VARIANT
    [TestMethod]
    public void RunsTheFaultVariantWithItsReferencedAssemblyAndLiteralProperties()
    {
        Assert.AreEqual("fault", VariantReference.CompiledVariant);
        var assembly = typeof(GreetingTests).Assembly;
        var properties = assembly.GetCustomAttributes<AssemblyMetadataAttribute>().ToDictionary(item => item.Key, item => item.Value);
        Assert.AreEqual("""  left;UnexpectedProperty=assigned,--verbosity quiet %3B $(Configuration) "quoted" \ right  """, properties["FixtureLiteral"]);
        Assert.AreEqual("", properties["UnexpectedProperty"]);
    }
#else
    [TestMethod]
    public void GreetsByName()
    {
        Assert.AreEqual("Hello, CI", Greeting.For("CI"));
        Assert.AreEqual("ordinary", VariantReference.CompiledVariant);
    }
#endif

    [TestMethod]
    public void RunsFromTheConfiguredBuildOutput()
    {
        var configuration = typeof(GreetingTests).Assembly.GetCustomAttribute<AssemblyConfigurationAttribute>()?.Configuration;
        Assert.IsTrue(configuration is "Release" or "FaultTests", $"Unexpected build configuration: {configuration}");
        var targetDirectory = new DirectoryInfo(AppContext.BaseDirectory);
#if FIXTURE_VARIANT
        Assert.AreEqual("Fault Tests", targetDirectory.Parent?.Name);
        Assert.AreEqual(configuration, targetDirectory.Parent?.Parent?.Name);
#else
        Assert.AreEqual(configuration, targetDirectory.Parent?.Name);
#endif
    }
}
