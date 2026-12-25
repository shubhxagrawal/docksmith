require "sinatra"

set :bind, "0.0.0.0"
set :port, 4567
set :host_authorization, { permitted_hosts: [] }

get "/" do
  "hello from ruby"
end
