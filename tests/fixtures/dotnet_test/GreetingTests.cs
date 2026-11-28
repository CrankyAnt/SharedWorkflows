using System.Reflection;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace GreetingFixture;

[TestClass]
public class GreetingTests
{
    [TestMethod]
    public void GreetsByName()
    {
        Assert.AreEqual("Hello, CI", Greeting.For("CI"));
    }

    [TestMethod]
    public void RunsFromTheConfiguredBuildOutput()
    {
        var configuration = typeof(GreetingTests).Assembly.GetCustomAttribute<AssemblyConfigurationAttribute>()?.Configuration;
        Assert.IsTrue(configuration is "Release" or "FaultTests", $"Unexpected build configuration: {configuration}");
        var targetDirectory = new DirectoryInfo(AppContext.BaseDirectory);
        Assert.AreEqual(configuration, targetDirectory.Parent?.Name);
    }
}
