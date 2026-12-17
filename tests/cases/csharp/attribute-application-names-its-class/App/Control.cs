namespace App;

// a class that shares the attribute's short name but is not an attribute
public sealed class Route { public string Path = ""; }

public sealed class Router
{
    public Route Make() => new Route();
    public void Use(Route r) { }
}
