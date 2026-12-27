#include <absl/base/config.h>
#include <clickhouse/columns/decimal.h>

#ifdef WITH_GRPC
#include <grpcpp/security/credentials.h>
#endif

static_assert(ABSL_LTS_RELEASE_VERSION == 20260526 && ABSL_LTS_RELEASE_PATCH_LEVEL == 0);

int main()
{
    // Exercise the public ABI without opening a database or RPC connection.
    clickhouse::ColumnDecimal values(30, 1);
    values.Append(clickhouse::Int128{5});
#ifdef WITH_GRPC
    if (!grpc::SslCredentials({})) {
        return 1;
    }
#endif
    return values.Size() == 1 ? 0 : 1;
}
