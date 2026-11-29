namespace GreetingReferenceFixture;

public static class VariantReference
{
    public static string CompiledVariant =>
#if FIXTURE_VARIANT
        "fault";
#else
        "ordinary";
#endif
}
