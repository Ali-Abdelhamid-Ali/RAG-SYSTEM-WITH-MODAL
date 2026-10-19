"""Only the dependency contract used in offline source tests; not Werkzeug proof."""
class ResponseDouble:
    def __init__(self,data,status=200,mimetype=None,headers=None):
        self.data=data;self.status_code=status;self.mimetype=mimetype;self.headers=headers or {}
