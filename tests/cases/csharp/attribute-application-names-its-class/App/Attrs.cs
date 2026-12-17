using System;
namespace App;

public sealed class RouteAttribute : Attribute
{
    public RouteAttribute(string template) { Template = template; }
    public string Template { get; }
    public int Order { get; set; }
}

public sealed class MarkerAttribute : Attribute { }

[Marker]
public sealed class Api
{
    [Route("/x", Order = 2)]
    public void X() { }

    [Marker, Route("/y")]
    public void Y() { }

    [RouteAttribute("/z")]
    public void Z() { }

    [Obsolete]
    public void Old() { }
}
