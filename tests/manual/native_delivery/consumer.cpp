#if defined(FORGE_PROBE_COBALT)
#include <boost/asio/io_context.hpp>
#include <boost/cobalt/io/ssl.hpp>

int main()
{
    boost::asio::io_context io;
    boost::cobalt::io::ssl::context tls(boost::cobalt::io::ssl::context::tls_client);
    boost::cobalt::io::ssl::stream stream(tls, io.get_executor());
    return stream.secure() ? 1 : 0;
}
#elif defined(FORGE_PROBE_NNG)
#include <nng/nng.h>

int main()
{
    return nng_version()[0] != '\0' ? 0 : 1;
}
#elif defined(FORGE_PROBE_GRPC)
#include <grpcpp/security/credentials.h>
#include <openssl/ssl.h>
#include <zlib.h>

#include <array>
#include <memory>

int main()
{
    std::unique_ptr<SSL_CTX, decltype(&SSL_CTX_free)> context{SSL_CTX_new(TLS_method()), SSL_CTX_free};
    auto credentials = grpc::SslCredentials({});
    constexpr std::array<Bytef, 4> input{1, 2, 3, 4};
    std::array<Bytef, 64> compressed{};
    auto size = static_cast<uLongf>(compressed.size());
    return context && credentials
            && compress(compressed.data(), &size, input.data(), input.size()) == Z_OK
        ? 0 : 1;
}
#elif defined(FORGE_PROBE_HPX)
#include <hpx/version.hpp>

int main()
{
    return hpx::full_version() != 0 ? 0 : 1;
}
#elif defined(FORGE_PROBE_FOLLY)
#include <folly/Demangle.h>

#include <typeinfo>

int main()
{
    return folly::demangle(typeid(int)).empty() ? 1 : 0;
}
#else
#error "Select a native consumer probe"
#endif
