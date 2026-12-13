# get_timeout returns 0 instead of the default 30

`get_timeout(None)` should return the default timeout (30). An explicit `0` must be honoured as 0.
