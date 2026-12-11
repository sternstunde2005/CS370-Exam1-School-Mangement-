from app import app, init_db
from privacy import PrivateRequestHandler

if __name__ == '__main__':
    init_db()
    app.run(host='127.0.0.1', port=5000, debug=False, request_handler=PrivateRequestHandler)
