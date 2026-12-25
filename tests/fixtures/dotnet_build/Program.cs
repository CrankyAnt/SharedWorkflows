// A server that runs until it is stopped: a part that started it would never pass.
Console.WriteLine("Hello, CI");
Thread.Sleep(Timeout.Infinite);
